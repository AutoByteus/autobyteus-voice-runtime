import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from speech_backends import TranscriptionResult, warm_up_pcm
from transcription_server import TranscriptionServer, Busy, MAX_BYTES


def form(rate=16000, seconds=1):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", ""))
        file.writeframes(warm_up_pcm() * seconds)
    return (b'--sample\r\nContent-Disposition: form-data; name="file"; filename="clip.wav"\r\n\r\n'
            + buf.getvalue() + b'\r\n--sample\r\nContent-Disposition: form-data; name="language"\r\n\r\nzh\r\n--sample--\r\n')


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.transcribe.return_value = TranscriptionResult("private words", "zh")
        self.server = TranscriptionServer(("127.0.0.1", 0), self.service, "sample", "secret")
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, args=(.03,), daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def call(self, status, data=None, key="secret", **headers):
        if key:
            headers["Authorization"] = "Bearer " + key
        headers["Content-Type"] = "multipart/form-data; boundary=sample"
        with contextlib.closing(http.client.HTTPConnection(*self.server.server_address, timeout=3)) as client:
            client.request("GET" if data is None else "POST", "/v1/models" if data is None else "/v1/audio/transcriptions",
                           data, headers)
            # HTTP/1.0 close follows the metadata write in the handler's finally.
            with client.sock.dup() as connection:
                reply = client.getresponse()
                result = json.loads(reply.read())
                self.assertFalse(connection.recv(1))
            self.assertEqual(reply.status, status)
            return result

    def test_key_on_loopback_and_metadata_only_on_remote(self):
        self.call(401, key=None)
        self.call(401, data=form(), key="wrong")
        self.assertEqual(self.call(200)["data"][0]["id"], "sample")
        log = io.StringIO()
        with patch("ipaddress.ip_address", return_value=Mock(is_loopback=False)), contextlib.redirect_stderr(log):
            self.assertTrue(self.call(200, form()) == {"text": "private words", "language": "zh"})
            self.assertEqual(self.service.transcribe.call_count, 1)
            self.assertTrue(self.service.transcribe.call_args.args == (warm_up_pcm(), "zh"))
            self.service.transcribe.side_effect = RuntimeError("private words")
            self.assertFalse("private words" in str(self.call(500, form())))
            self.service.transcribe.side_effect = None
            self.service.transcribe.return_value = TranscriptionResult("", None)
            self.assertTrue(self.call(200, form(seconds=0)) == {"text": ""})
            self.call(200)
        self.assertFalse("private" in log.getvalue() or "secret" in log.getvalue())
        lines = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertTrue(all(set(line) == {"type", "at", "from", "seconds", "outcome"} for line in lines))
        self.assertEqual([line["outcome"] for line in lines], ["transcribed", "failed", "no-speech", "models"])
        self.assertEqual([line["seconds"] for line in lines], [1, 1, 0, 0])

    def test_limits_before_recognition(self):
        self.call(413, b"", **{"Content-Length": str(MAX_BYTES + 1)})
        self.call(401, b"", key="wrong", **{"Content-Length": str(MAX_BYTES + 1)})
        self.call(400, form(48000))
        self.call(400, b"not multipart")
        self.service.transcribe.assert_not_called()
        self.service.transcribe.side_effect = Busy()
        self.call(503, form())

    def test_refused_upload_gets_http_error_not_connection_reset(self):
        body = form(seconds=10)
        route = "/v1/audio/transcriptions"
        for key, path, status in [("old", route, 401), ("secret", "/unknown", 404), ("secret", route, 400)]:
            with self.subTest(status=status), patch("transcription_server.recording") as parse:
                with contextlib.closing(http.client.HTTPConnection(*self.server.server_address, timeout=3)) as client:
                    client.putrequest("POST", path)
                    client.putheader("Authorization", "Bearer " + key)
                    client.putheader("Content-Type", "multipart/form-data; boundary=sample")
                    client.putheader("Content-Length", str(len(body)))
                    if status == 400:
                        client.putheader("Transfer-Encoding", "unsupported")
                    client.endheaders(body[:1024])
                    # Let the server handle the headers while the upload is still in flight.
                    select.select([client.sock], [], [], .1)
                    for offset in range(1024, len(body), 8192):
                        client.send(body[offset:offset + 8192])
                    reply = client.getresponse()
                    self.assertEqual(reply.status, status)
                    self.assertIn("error", json.loads(reply.read()))
                parse.assert_not_called()
        self.service.transcribe.assert_not_called()


class LaunchTests(unittest.TestCase):
    def test_import_can_inspect_stdin_on_first_load_and_idle_reload(self):
        # A native module can query the standard handles during import. On Windows,
        # a pending synchronous read on the same pipe blocks even a peek.
        with tempfile.TemporaryDirectory() as root:
            Path(root, "handle_probe.py").write_text("""
import os
if os.name == "nt":
    import _winapi, msvcrt
    _winapi.PeekNamedPipe(msvcrt.get_osfhandle(0))
""")
            code = """
import sys, threading
from unittest.mock import Mock
from transcription_server import watch_parent
from transcription_service import TranscriptionService

class Backend:
    def load(self):
        import handle_probe
        del sys.modules["handle_probe"]
    def warm_up(self): pass
    def transcribe_pcm16(self, data, language): pass
    def unload(self): pass

ended = threading.Event()
threading.Thread(target=watch_parent, args=(ended,), daemon=True).start()
assert not ended.wait(.2)
service = TranscriptionService(Backend(), lambda seconds, release: Mock(fire=release))
service.idle.fire()
service.transcribe(bytes(6000), None)
print("reloaded", flush=True)
assert ended.wait(4)
"""
            runtime = str(Path(__file__).resolve().parents[1] / "runtime")
            with subprocess.Popen([sys.executable, "-B", "-c", code], cwd=root,
                                  env=dict(os.environ, PYTHONPATH=runtime), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                # Bound a regression without closing stdin (which would unblock the import).
                timeout = threading.Timer(8, child.kill)
                timeout.start()
                try:
                    self.assertEqual(child.stdout.readline().strip(), "reloaded")
                    self.assertEqual(child.communicate(timeout=5), ("", ""))
                    self.assertEqual(child.returncode, 0)
                finally:
                    timeout.cancel()

    def test_pipe_eof_during_and_after_warm_up(self):
        with tempfile.TemporaryDirectory() as root:
            # Stand-ins for the loaded detector and MLX; keep the real launcher entry point.
            Path(root, "sitecustomize.py").write_text("""
import sys
from unittest.mock import Mock
sys.modules["speech_activity"] = Mock()
sys.modules["mlx"] = Mock()
sys.modules["mlx.core"] = Mock()
""")
            Path(root, "mlx_whisper").mkdir()
            Path(root, "mlx_whisper/__init__.py").touch()
            Path(root, "mlx_whisper/transcribe.py").write_text("""
import os, sys, time
class ModelHolder:
    @staticmethod
    def get_model(path, dtype): pass
def transcribe(data, **options):
    assert len(data) == 16000
    if os.environ.get("PAUSE_WARM_UP"):
        print("warming", file=sys.stderr, flush=True)
        time.sleep(.5)
    return {"segments": []}
""")
            Path(root, "numpy.py").write_text("""
float32 = float
class Samples:
    def astype(self, dtype): return self
    def __truediv__(self, value): return [0] * self.count
def frombuffer(data, dtype):
    samples = Samples()
    samples.count = len(data) // 2
    return samples
""")
            cmd = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "runtime/voice_input_worker.py"),
                   "serve-http", "--backend", "mlx", "--model-path", root, "--host"]
            env = dict(os.environ, PYTHONPATH=root)
            env.pop("AUTOBYTEUS_TRANSCRIPTION_API_KEY", None)
            with subprocess.Popen(cmd + ["127.0.0.1", "--port", "0"], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                listening = json.loads(child.stdout.readline())
                self.assertEqual(listening["type"], "listening")
                self.assertGreater(listening["port"], 0)
                self.assertEqual(child.communicate(timeout=4), ("", ""))
                self.assertEqual(child.returncode, 0)
            env["PAUSE_WARM_UP"] = "1"
            with subprocess.Popen(cmd + ["127.0.0.1", "--port", "0"], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                self.assertEqual(child.stderr.readline().strip(), "warming")
                # Close while the backend is busy. Do not bind or announce a listener afterwards.
                self.assertEqual(child.communicate(timeout=4), ("", ""))
                self.assertEqual(child.returncode, 0)
            bad = subprocess.run(cmd + ["0.0.0.0", "--port", "0"], env=env, input="", text=True, capture_output=True)
            self.assertEqual(bad.returncode, 1)
            self.assertEqual(len(bad.stderr.splitlines()), 1)
            self.assertEqual(bad.stdout, "")
