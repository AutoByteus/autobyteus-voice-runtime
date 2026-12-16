import contextlib
import http.client
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from speech_backends import TranscriptionResult, warm_up_pcm
from transcription_server import TranscriptionServer, Busy, MAX_BYTES


def form(rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", ""))
        file.writeframes(warm_up_pcm())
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
            reply = client.getresponse()
            result = json.loads(reply.read())
            self.assertEqual(reply.status, status)
            return result

    def test_key_on_loopback_and_metadata_only_on_remote(self):
        self.call(401, key=None)
        self.call(401, data=form(), key="wrong")
        self.assertEqual(self.call(200)["data"][0]["id"], "sample")
        log = io.StringIO()
        with patch("ipaddress.ip_address", return_value=Mock(is_loopback=False)), contextlib.redirect_stderr(log):
            self.assertEqual(self.call(200, form()), {"text": "private words", "language": "zh"})
            self.service.transcribe.assert_called_once_with(warm_up_pcm(), "zh")
            self.service.transcribe.side_effect = RuntimeError("private words")
            self.assertNotIn("private words", str(self.call(500, form())))
        self.assertNotIn("private", log.getvalue())
        self.assertNotIn("secret", log.getvalue())
        self.assertEqual([json.loads(line)["outcome"] for line in log.getvalue().splitlines()], ["ok", "failed"])

    def test_limits_before_recognition(self):
        self.call(413, b"", **{"Content-Length": str(MAX_BYTES + 1)})
        self.call(400, form(48000))
        self.call(400, b"not multipart")
        self.service.transcribe.assert_not_called()
        self.service.transcribe.side_effect = Busy()
        self.call(503, form())

class LaunchTests(unittest.TestCase):
    def test_listening_after_warm_up_then_exit_on_pipe_eof(self):
        import subprocess
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as root:
            Path(root, "mlx_whisper.py").write_text("""
def transcribe(data, **options):
    assert len(data) == 16000
    return {"text": "hello"}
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
            bad = subprocess.run(cmd + ["0.0.0.0", "--port", "0"], env=env, input="", text=True, capture_output=True)
            self.assertEqual(bad.returncode, 1)
            self.assertEqual(len(bad.stderr.splitlines()), 1)
            self.assertEqual(bad.stdout, "")
