"""The AutoByteus Transcription Server: one model, HTTP, no audio files."""
from datetime import datetime, timezone
from email.parser import BytesHeaderParser
import errno
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import signal
import sys
import threading
import warnings
import wave

from speech_backends import build_backend
from transcription_service import Busy, TranscriptionService

MAX_BYTES = 25 * 1024 * 1024


def recording(headers, body):
    boundary = headers.get_boundary()
    if headers.get_content_type() != "multipart/form-data" or not boundary or len(boundary) > 70:
        raise ValueError()
    # Parse only the MIME headers as email. Never reinterpret binary PCM as lines of text.
    parts = body.split(b"--" + boundary.encode("ascii"), 16)
    if parts[0] or parts[-1].strip() != b"--":
        raise ValueError()
    fields = {}
    for part in parts[1:-1]:
        raw, separator, data = part[2:-2].partition(b"\r\n\r\n")
        if not separator or len(raw) > 8192 or not part.startswith(b"\r\n") or not part.endswith(b"\r\n"):
            raise ValueError()
        disposition = BytesHeaderParser().parsebytes(raw)
        name = disposition.get_param("name", header="content-disposition")
        if name in fields:
            raise ValueError()
        fields[name] = data
    with wave.open(io.BytesIO(fields["file"]), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (16000, 1, 2, "NONE"):
            raise ValueError()
        size = wav.getnframes()
        pcm = wav.readframes(size)
        if len(pcm) != 2 * size:
            raise ValueError()
    return pcm, fields.get("language", b"").decode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # BaseHTTPRequestHandler otherwise logs the client's request line.
        pass

    def send_json(self, status, payload, outcome):
        self.outcome = outcome
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def fail(self, status, reason, outcome="failed", *, unread=0):
        # Closing mid-upload can turn a refusal into a connection reset at the client.
        # Discard only an in-limit body; never parse rejected audio or wait for an oversized one.
        while 0 < unread <= MAX_BYTES:
            chunk = self.rfile.read(min(unread, 64 * 1024))
            if not chunk:
                break
            unread -= len(chunk)
        self.send_json(status, {"error": {"message": reason}}, outcome)

    def dispatch(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if self.server.key:
            value = self.headers.get("Authorization", "").encode()
            if not hmac.compare_digest(value, b"Bearer " + self.server.key):
                return self.fail(401, "The transcription server refused the key.", "refused-key", unread=length)
        if self.command == "GET" and self.path == "/v1/models":
            model = {"id": self.server.model, "object": "model"}
            return self.send_json(200, {"object": "list", "data": [model]}, "models")
        if self.command != "POST" or self.path != "/v1/audio/transcriptions":
            return self.fail(404, "Unknown transcription route.", unread=length)
        if length > MAX_BYTES:
            return self.fail(413, "Recording too large.", "too-large")
        if length <= 0 or self.headers.get("Transfer-Encoding"):
            return self.unsupported_audio(unread=length)
        try:
            pcm, language = recording(self.headers, self.rfile.read(length))
        except (ValueError, KeyError, EOFError, wave.Error):
            return self.unsupported_audio()
        self.seconds = len(pcm) / 32000
        try:
            result = self.server.service.transcribe(pcm, language)
        except Busy:
            return self.fail(503, "Transcription server busy.", "busy")
        except Exception:
            return self.fail(500, "Transcription failed.")
        answer = {"text": result.text}
        if result.detected_language:
            answer["language"] = result.detected_language
        self.send_json(200, answer, "transcribed" if result.text else "no-speech")

    def unsupported_audio(self, unread=0):
        self.fail(400, "Expected a 16 kHz mono PCM16 WAV.", "unsupported-audio", unread=unread)

    def do_POST(self):
        self.seconds, self.outcome = 0, "failed"
        address = self.client_address[0]
        try:
            self.dispatch()
        except OSError:  # client disconnected
            self.outcome = "failed"
        finally:
            if not ipaddress.ip_address(address).is_loopback:
                print(json.dumps({"type": "request", "at": datetime.now(timezone.utc).isoformat(),
                                  "from": address, "seconds": self.seconds, "outcome": self.outcome}),
                      file=sys.stderr, flush=True)

    do_GET = do_POST


class TranscriptionServer(ThreadingHTTPServer):
    def __init__(self, address, service, model, key):
        self.service = service
        self.model = model
        self.key = key.encode() if key else None
        super().__init__(address, Handler)

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(30)
        return conn, peer

    def handle_error(self, request, client_address):
        # Do not let a parser/library exception expose the request.
        print("Transcription request failed.", file=sys.stderr)


def watch_parent(stopped):
    if os.name == "nt":
        # A pending ReadFile on stdin blocks native imports that query the same
        # handle, including during idle reload. This pipe carries no data (C-2).
        from ctypes import windll
        from ctypes.wintypes import HANDLE
        import msvcrt
        pipe = HANDLE(msvcrt.get_osfhandle(0))
        while windll.kernel32.PeekNamedPipe(pipe, None, 0, None, None, None):
            if stopped.wait(.1):
                return
    else:
        while os.read(0, 1):
            pass
    stopped.set()


def serve(args, key):
    stopped = threading.Event()
    threading.Thread(target=watch_parent, args=(stopped,), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if args.host != "127.0.0.1" and not key:
            raise ValueError("sharing requires an API key")
        model = Path(args.model_path)
        if not model.is_dir():
            raise ValueError(f"model folder not found: {model}")
        warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")
        backend = build_backend(args.backend, str(model))
        service = TranscriptionService(backend, threading.Timer)
        if stopped.is_set():
            return 0
        server = TranscriptionServer((args.host, args.port), service, model.name, key)
    except Exception as error:
        reason = " ".join(str(error).splitlines())
        if isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
            reason = f"port {args.port} is in use by another program."
        print(f"Voice Input worker could not start the transcription server: {reason}", file=sys.stderr)
        return 1
    with server:
        if stopped.is_set():
            return 0
        print(json.dumps({"type": "listening", "port": server.server_port}), flush=True)
        server.timeout = .2
        while not stopped.is_set():
            server.handle_request()
    return 0
