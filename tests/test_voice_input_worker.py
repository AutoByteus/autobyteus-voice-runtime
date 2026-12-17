import contextlib
import io
import json
import math
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Optional
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = PROJECT_ROOT / "runtime" / "voice_input_worker.py"
sys.path.insert(0, str(MODULE_PATH.parent))
import speech_backends
import voice_input_worker


def write_wav(file_path: Path, samples: list[int], sample_rate: int = 16000) -> None:
    payload = b"".join(struct.pack("<h", sample) for sample in samples)
    with wave.open(str(file_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(payload)


class VoiceInputWorkerTests(unittest.TestCase):
    def test_normalize_language_mode(self) -> None:
        self.assertIsNone(speech_backends.normalize_language_mode(None))
        self.assertIsNone(speech_backends.normalize_language_mode("auto"))
        self.assertEqual(speech_backends.normalize_language_mode("en"), "en")
        self.assertEqual(speech_backends.normalize_language_mode("zh"), "zh")
        self.assertIsNone(speech_backends.normalize_language_mode("de"))

    def test_prepare_model_install_downloads_into_model_directory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="voice-input-worker-model-") as temp_dir_name:
            model_path = Path(temp_dir_name) / "model"

            def fake_snapshot_download(*, repo_id: str, local_dir: str, local_dir_use_symlinks: bool, revision=None):
                self.assertEqual(repo_id, "fixtures/model")
                self.assertEqual(local_dir, str(model_path))
                self.assertFalse(local_dir_use_symlinks)
                self.assertEqual(revision, "main")
                Path(local_dir).mkdir(parents=True, exist_ok=True)
                (Path(local_dir) / "weights.bin").write_text("fixture", encoding="utf-8")

            fake_hf_module = ModuleType("huggingface_hub")
            fake_hf_module.snapshot_download = fake_snapshot_download  # type: ignore[attr-defined]

            with mock.patch.dict("sys.modules", {"huggingface_hub": fake_hf_module}):
                speech_backends.prepare_model_install(str(model_path), "fixtures/model", "main")

            self.assertTrue((model_path / "weights.bin").exists())


def run_serve(backend_kind: str, model_path: str, stdin_text: str = "") -> tuple[int, list[dict], str]:
    """Runs `main()` as `serve`; returns the exit code, the stdout messages and the stderr text."""
    stdout, stderr = io.StringIO(), io.StringIO()
    argv = ["voice_input_worker.py", "serve", "--backend", backend_kind, "--model-path", model_path]
    with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = voice_input_worker.main()
    messages = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    return code, messages, stderr.getvalue()


class RecordingBackend(speech_backends.Backend):
    """A stand-in backend: records the start's order and the warm-up clip it was given."""

    def __init__(self, events: list, fail_with: Optional[Exception] = None, warn: Optional[str] = None):
        self.events = events
        self.fail_with = fail_with
        self.warn = warn
        self.clip_path: Optional[str] = None
        self.clip_facts: dict = {}

    def load(self) -> None:
        self.events.append("load")
        if self.warn:
            warnings.warn(self.warn)

    def transcribe_file(self, audio_path, language_mode):
        if self.clip_path is not None:
            self.events.append(("transcribe", audio_path, language_mode))
            if Path(audio_path).name == "silence.wav":
                return speech_backends.TranscriptionResult("", None)
            return speech_backends.TranscriptionResult(text="hello", detected_language="en")
        self.events.append("warm-up")
        self.clip_path = audio_path
        with wave.open(audio_path, "rb") as wav_file:
            self.clip_facts = {
                "channels": wav_file.getnchannels(), "width": wav_file.getsampwidth(),
                "rate": wav_file.getframerate(), "frames": wav_file.getnframes(),
            }
        if self.fail_with:
            raise self.fail_with


class WorkerStartTests(unittest.TestCase):
    """`serve` writes `ready` only after the backend loaded and transcribed the warm-up clip (AC-001, AC-004)."""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="voice-input-worker-start-")
        self.model_path = str(Path(self._temp.name) / "model")
        Path(self.model_path).mkdir()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def serve_with(self, backend: RecordingBackend, stdin_text: str = "", backend_kind: str = "mlx"):
        def build(kind: str, model_path: str):
            backend.events.append(("build", kind, model_path))
            return backend
        original_emit = voice_input_worker.emit

        def recording_emit(payload):
            backend.events.append(("emit", payload.get("type") or payload.get("requestId")))
            original_emit(payload)

        with mock.patch.object(voice_input_worker, "build_backend", build), \
                mock.patch.object(voice_input_worker, "emit", recording_emit):
            return run_serve(backend_kind, self.model_path, stdin_text)

    def test_writes_ready_only_after_load_returned(self) -> None:
        events: list = []
        backend = RecordingBackend(events)
        code, messages, stderr = self.serve_with(backend)
        self.assertEqual(code, 0)
        self.assertEqual(messages, [{"type": "ready", "backendKind": "mlx"}])
        self.assertEqual(events, [("build", "mlx", self.model_path), "load", "warm-up", ("emit", "ready")])
        self.assertEqual(stderr, "")

    def test_warm_up_clip_is_a_one_second_wav_removed_after_the_start(self) -> None:
        backend = RecordingBackend([])
        self.serve_with(backend)
        self.assertEqual(backend.clip_facts, {"channels": 1, "width": 2, "rate": 16000, "frames": 16000})
        self.assertIsNotNone(backend.clip_path)
        self.assertFalse(Path(backend.clip_path).exists())

    def test_failed_load_writes_no_ready_one_stderr_line_and_exits_1(self) -> None:
        events: list = []
        backend = RecordingBackend(events, fail_with=RuntimeError("Unsupported model binary version.\nSecond line"))
        code, messages, stderr = self.serve_with(backend, stdin_text='{"type":"transcribe-file","requestId":"r0"}\n',
                                                 backend_kind="faster-whisper")
        self.assertEqual(code, 1)
        self.assertEqual(messages, [])
        self.assertEqual(stderr, "Voice Input worker could not start the faster-whisper backend: "
                                 "RuntimeError: Unsupported model binary version. Second line\n")
        self.assertNotIn(("emit", "ready"), events)
        self.assertFalse(Path(backend.clip_path).exists())

    def test_missing_model_folder_is_a_start_failure_with_its_own_reason(self) -> None:
        missing = str(Path(self._temp.name) / "missing-model")
        events: list = []
        backend = RecordingBackend(events)

        def build(kind: str, model_path: str):
            events.append("build")
            return backend
        with mock.patch.object(voice_input_worker, "build_backend", build):
            code, messages, stderr = run_serve("mlx", missing)
        self.assertEqual(code, 1)
        self.assertEqual(messages, [])
        self.assertEqual(stderr, f"Voice Input worker could not start the mlx backend: model folder not found: {missing}\n")
        self.assertEqual(events, [])

    def test_known_urllib3_openssl_warning_stays_off_stderr(self) -> None:
        backend = RecordingBackend([], warn="urllib3 v2 only supports OpenSSL 1.1.1+, currently the 'ssl' module is compiled with 'LibreSSL 2.8.3'.")
        with warnings.catch_warnings():
            warnings.simplefilter("default")
            code, _, stderr = self.serve_with(backend)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

    def test_serves_requests_after_ready_with_unchanged_replies(self) -> None:
        silence = Path(self._temp.name) / "silence.wav"
        write_wav(silence, [0] * 3200)
        tone = Path(self._temp.name) / "tone.wav"
        write_wav(tone, [int(10000 * math.sin((index / 16000.0) * 2.0 * math.pi * 440.0)) for index in range(8000)])
        requests = "\n".join(json.dumps(request) for request in [
            {"type": "transcribe-file", "requestId": "r0", "audioPath": str(silence), "languageMode": "en"},
            {"type": "transcribe-file", "requestId": "r1", "audioPath": str(tone), "languageMode": "auto"},
            {"type": "ping", "requestId": "r2"},
        ]) + "\n"
        backend = RecordingBackend([])
        code, messages, _ = self.serve_with(backend, stdin_text=requests)
        self.assertIn(("transcribe", str(silence), "en"), backend.events)
        self.assertEqual(code, 0)
        self.assertTrue(messages == [
            {"type": "ready", "backendKind": "mlx"},
            {"requestId": "r0", "ok": True, "text": "", "detectedLanguage": None, "noSpeech": True, "error": None},
            {"requestId": "r1", "ok": True, "text": "hello", "detectedLanguage": "en", "noSpeech": False, "error": None},
            {"requestId": "r2", "ok": False, "text": "", "detectedLanguage": None, "noSpeech": False,
             "error": "Unsupported request type: ping"},
        ])


class BackendLoadTests(unittest.TestCase):
    """Each backend's `load` imports its library, loads the model and really transcribes the clip (stand-in libraries)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.warm_up = speech_backends.write_warm_up_clip(directory.name)
        request = Path(directory.name) / "request.wav"
        write_wav(request, [1] * 2400)
        self.request = str(request)

    def test_mlx_load_transcribes_the_clip_through_the_public_call_and_requests_reuse_it(self) -> None:
        calls: list = []

        def fake_transcribe(audio_path, **kwargs):
            calls.append((audio_path, kwargs))
            return {"text": "unfiltered", "language": "en", "segments": [
                {"text": " x", "no_speech_prob": 0.77, "compression_ratio": 1.0},
                {"text": " hi ", "no_speech_prob": 0.54, "compression_ratio": 1.0},
            ]}

        fake_mlx = ModuleType("mlx_whisper")
        fake_mlx.transcribe = fake_transcribe  # type: ignore[attr-defined]
        backend = speech_backends.MlxBackend("/models/whisper-small-mlx")
        with mock.patch.dict("sys.modules", {"mlx_whisper": fake_mlx}):
            backend.load()
            backend.transcribe_file(self.warm_up, "en")
        self.assertEqual(calls, [(self.warm_up, {"path_or_hf_repo": "/models/whisper-small-mlx", "language": "en"})])
        # Requests use what `load` imported: no library import after the start.
        with mock.patch.dict("sys.modules", {"mlx_whisper": None}):
            result = backend.transcribe_file(self.request, None)
        self.assertTrue(result == speech_backends.TranscriptionResult("hi", "en"))
        self.assertEqual(calls[-1], (self.request, {"path_or_hf_repo": "/models/whisper-small-mlx"}))

    def test_faster_whisper_reuses_the_model_and_consumes_segments_on_every_call(self) -> None:
        constructed: list = []
        transcribed: list = []
        consumed: list = []

        class FakeWhisperModel:
            def __init__(self, model_path, **kwargs):
                constructed.append((model_path, kwargs))

            def transcribe(self, audio_path, **kwargs):
                transcribed.append((audio_path, kwargs))

                def segments():
                    consumed.append(audio_path)
                    yield SimpleNamespace(text=" h", no_speech_prob=0.1, compression_ratio=1.0)
                    yield SimpleNamespace(text=" x", no_speech_prob=0.1, compression_ratio=12.5)
                    yield SimpleNamespace(text="i ", no_speech_prob=0.1, compression_ratio=1.0)

                return segments(), SimpleNamespace(language="en")

        fake_fw = ModuleType("faster_whisper")
        fake_fw.WhisperModel = FakeWhisperModel  # type: ignore[attr-defined]
        backend = speech_backends.FasterWhisperBackend("/models/faster-whisper-small")
        with mock.patch.dict("sys.modules", {"faster_whisper": fake_fw}):
            backend.load()
            backend.transcribe_file(self.warm_up, "en")
        self.assertEqual(constructed, [("/models/faster-whisper-small", {"device": "cpu", "compute_type": "int8"})])
        self.assertEqual(transcribed, [(self.warm_up, {
            "language": "en", "beam_size": 1, "condition_on_previous_text": False,
        })])
        self.assertEqual(consumed, [self.warm_up])
        with mock.patch.dict("sys.modules", {"faster_whisper": None}):
            result = backend.transcribe_file(self.request, "en")
        self.assertTrue(result == speech_backends.TranscriptionResult("hi", "en"))
        self.assertEqual(transcribed[-1], (self.request, transcribed[0][1]))
        self.assertEqual(consumed, [self.warm_up, self.request])
        self.assertEqual(len(constructed), 1)


class SpeechDecisionTests(unittest.TestCase):
    def test_scores_keep_boundaries_and_original_spacing(self):
        segments = [
            (" a", 0.54, 1.0), (" x", 0.77, 1.0), (" x", 0.1, 12.5),
            (" b", 0.65, 2.4), (" 中", 0.1, 1.0), ("文 ", 0.1, 1.0),
        ]
        self.assertTrue(speech_backends.spoken_text(segments) == "a b 中文")
        self.assertFalse(speech_backends.spoken_text([("x", 0.651, 1.0), ("y", 0.1, 2.401)]))

    def test_short_pcm_and_files_skip_model_but_exactly_150_ms_reaches_it(self):
        backend = speech_backends.Backend()
        empty = speech_backends.TranscriptionResult("", None)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(backend, "_transcribe_audio") as transcribe:
            path = Path(root) / "take.wav"
            write_wav(path, [1] * 7199, 48000)
            self.assertEqual(backend.transcribe_file(str(path), None), empty)
            self.assertEqual(backend.transcribe_pcm16(bytes(4798), None), empty)
            self.assertEqual(transcribe.call_count, 0)
            write_wav(path, [1] * 7200, 48000)
            backend.transcribe_file(str(path), None)
            with mock.patch.dict("sys.modules", {"numpy": mock.MagicMock()}):
                backend.transcribe_pcm16(bytes(4800), None)
            self.assertEqual(transcribe.call_count, 2)

    def test_rejected_segments_leave_no_language_on_either_backend(self):
        segment = {"text": "x", "no_speech_prob": 0.77, "compression_ratio": 1.0}
        mlx = speech_backends.MlxBackend("model")
        mlx._transcribe = mock.Mock(return_value={"segments": [segment], "language": "en"})
        faster = speech_backends.FasterWhisperBackend("model")
        faster._model = mock.Mock()
        faster._model.transcribe.return_value = ([SimpleNamespace(**segment)], SimpleNamespace(language="en"))
        with tempfile.TemporaryDirectory() as root:
            path = speech_backends.write_warm_up_clip(root)
            for backend in [mlx, faster]:
                self.assertTrue(backend.transcribe_file(path, None) == speech_backends.TranscriptionResult("", None))


class StartFailureProcessTests(unittest.TestCase):
    """AC-007: the worker file run as the launcher runs it; import-time output counts too."""

    def test_missing_model_folder_gives_no_stdout_one_stderr_line_and_exit_1(self) -> None:
        with tempfile.TemporaryDirectory(prefix="voice-input-worker-process-") as temp_dir_name:
            missing = str(Path(temp_dir_name) / "no-such-model")
            completed = subprocess.run(
                [sys.executable, str(MODULE_PATH), "serve", "--backend", "mlx", "--model-path", missing],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(completed.stdout, "")
        lines = completed.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, completed.stderr)
        self.assertTrue(lines[0].startswith("Voice Input worker could not start the mlx backend:"), lines[0])
        self.assertEqual(completed.returncode, 1)


if __name__ == "__main__":
    unittest.main()
