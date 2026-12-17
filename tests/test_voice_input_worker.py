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


class RecordingBackend:
    """A stand-in backend: records load, warm-up, and request order."""

    def __init__(self, events: list, fail_with: Optional[Exception] = None, warn: Optional[str] = None):
        self.events = events
        self.fail_with = fail_with
        self.warn = warn

    def load(self) -> None:
        self.events.append("load")
        if self.warn:
            warnings.warn(self.warn)

    def warm_up(self):
        self.events.append("warm-up")
        if self.fail_with:
            raise self.fail_with

    def transcribe_file(self, audio_path, language_mode):
        self.events.append(("transcribe", audio_path, language_mode))
        if Path(audio_path).name == "silence.wav":
            return speech_backends.TranscriptionResult("", None)
        return speech_backends.TranscriptionResult(text="hello", detected_language="en")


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

    def test_failed_warm_up_writes_no_ready_one_stderr_line_and_exits_1(self) -> None:
        events: list = []
        backend = RecordingBackend(events, fail_with=RuntimeError("Unsupported model binary version.\nSecond line"))
        code, messages, stderr = self.serve_with(backend, stdin_text='{"type":"transcribe-file","requestId":"r0"}\n',
                                                 backend_kind="faster-whisper")
        self.assertEqual(code, 1)
        self.assertEqual(messages, [])
        self.assertEqual(stderr, "Voice Input worker could not start the faster-whisper backend: "
                                 "RuntimeError: Unsupported model binary version. Second line\n")
        self.assertNotIn(("emit", "ready"), events)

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


class SpeechDecisionTests(unittest.TestCase):
    def setUp(self):
        self.activity = mock.Mock()
        self.backend = speech_backends.Backend("model", self.activity)
        patch = mock.patch.object(self.backend, "_transcribe_audio")
        self.decode = patch.start()
        self.addCleanup(patch.stop)

    def test_repetition_filter_preserves_word_spacing(self):
        chunks = [[(" a", 1.0, 0), (" x", 2.41, 0), (" b", 2.4, 0)], [(" 中", 1.0, 0), ("文 ", 1.0, 0)]]
        self.assertTrue(speech_backends.spoken_text(chunks) == "a b 中文")
        self.assertFalse(speech_backends.spoken_text([[("x", 12.5, 0)]]))

    def test_restart_can_repeat_words_from_several_segments(self):
        segments = [(" from yesterday's", 1.0, 0), (" meeting?", 1.0, 0), (" Yesterday's meeting.", 2.4, 2400)]
        self.assertTrue(speech_backends.spoken_text([segments]) == "from yesterday's meeting?")

    def test_partial_repeat_keeps_the_original_continuation_and_spacing(self):
        before = " Please send the slides from yesterday's meeting?"
        for repeated, expected in [
            (" yesterday's meeting. Next we test.", " Next we test."),
            (" the slides from yesterday's meeting? The weather", " The weather"),
        ]:
            self.assertTrue(speech_backends.repeated_head(before, repeated) == expected)
        chinese = "请发送昨天的会议记录。"
        self.assertTrue(speech_backends.repeated_head(chinese, "昨天的会议记录。") == "")
        self.assertTrue(speech_backends.repeated_head(chinese, "昨天的会议记录，下一步是测试。") == "下一步是测试。")

    def test_longest_match_and_six_normalized_letters_or_digits(self):
        trim = speech_backends.repeated_head
        self.assertTrue(trim(" abc123 abc123", " ＡＢＣ１２３ abc-123. Go!") == " Go!")
        self.assertTrue(trim(" office", " oﬃce: Ｄone!") == " Ｄone!")
        self.assertTrue(trim(" abcdef", " abcdeﬃ.") == " abcdeﬃ.")
        self.assertTrue(trim(" résumé", " résumé, Next") == " Next")
        self.assertTrue(trim(" a b c 12", " a-b-c-12.") == " a-b-c-12.")
        self.assertTrue(trim(" was outstanding", " standing ovation") == " standing ovation")

    def test_keep_repeats_in_one_window_or_across_chunks(self):
        a = (" repeat", 1.0, 0)
        b = (" repeat", 1.0, 123)
        self.assertTrue(speech_backends.spoken_text([[a, a], [b]]) == "repeat repeat repeat")

    def test_dropped_segment_is_not_in_the_text_but_still_marks_its_window(self):
        first = (" repeat", 1.0, 0)
        dropped = (" elsewhere", 2.41, 120)
        same = (" repeat", 1.0, 120)
        later = (" repeat", 1.0, 240)
        self.assertTrue(speech_backends.spoken_text([[first, dropped, same]]) == "repeat repeat")
        self.assertTrue(speech_backends.spoken_text([[first, dropped, later]]) == "repeat")

    def test_short_pcm_skips_detection_and_no_chunks_skip_recognition(self):
        empty = speech_backends.TranscriptionResult("", None)
        self.assertEqual(self.backend.transcribe_pcm16(bytes(4798), None), empty)
        self.activity.chunks.assert_not_called()
        self.activity.chunks.return_value = []
        with mock.patch.object(speech_backends, "_float_audio", return_value=[0] * 2400):
            self.assertEqual(self.backend.transcribe_pcm16(bytes(4800), None), empty)
        self.assertEqual(self.activity.chunks.call_count, 1)
        self.decode.assert_not_called()

    def test_decoder_gets_one_chunk_with_one_second_of_zeros_on_each_side(self):
        self.activity.chunks.return_value = [(100, 2000)]
        self.decode.return_value = ([("x", 2.41, 0)], "zh")
        pad = lambda audio, count: [0] * count + audio + [0] * count
        with mock.patch.dict("sys.modules", {"numpy": SimpleNamespace(pad=pad)}), \
                mock.patch.object(speech_backends, "_float_audio", return_value=list(range(2400))):
            result = self.backend.transcribe_pcm16(bytes(4800), "zh")
        self.assertTrue(result == speech_backends.TranscriptionResult("", None))
        data, language = self.decode.call_args.args
        self.assertEqual(language, "zh")
        self.assertEqual(len(data), 33900)
        self.assertFalse(any(data[:16000]) or any(data[-16000:]))
        self.assertTrue(data[16000:-16000] == list(range(100, 2000)))

    def test_decode_each_chunk_with_margins_and_use_first_kept_language(self):
        self.activity.chunks.return_value = [(10, 900), (1100, 2100), (2100, 2400)]
        self.decode.side_effect = [
            (iter([("x", 2.41, 0)]), "zh"),
            (iter([(" a", 2.4, 0), ("b", 1.0, 0)]), "en"),
            (iter([(" c", 1.0, 0), ("中", 1.0, 0), ("文 ", 1.0, 0)]), "zh"),
        ]
        pad = lambda audio, count: [0] * count + audio + [0] * count
        with mock.patch.dict("sys.modules", {"numpy": SimpleNamespace(pad=pad)}), \
                mock.patch.object(speech_backends, "_float_audio", return_value=list(range(2400))):
            result = self.backend.transcribe_pcm16(bytes(4800), None)
        self.assertTrue(result == speech_backends.TranscriptionResult("ab c中文", "en"))
        self.assertEqual(self.decode.call_count, 3)
        for call, (start, end) in zip(self.decode.call_args_list, self.activity.chunks.return_value):
            data, language = call.args
            self.assertIsNone(language)
            self.assertTrue(data == pad(list(range(start, end)), 16000))

    def test_requested_language_wins_and_empty_text_has_no_language(self):
        self.activity.chunks.return_value = [(0, 1200), (1200, 2400)]
        for compression, expected in [(2.4, ("中文", "zh")), (2.41, ("", None))]:
            self.decode.side_effect = [([("中", compression, 0)], "en"), ([("文", compression, 0)], "en")]
            with mock.patch.dict("sys.modules", {"numpy": mock.MagicMock()}):
                result = self.backend.transcribe_pcm16(bytes(4800), "zh")
            self.assertTrue(result == speech_backends.TranscriptionResult(*expected))
            self.assertEqual([call.args[1] for call in self.decode.call_args_list], ["zh", "zh"])
            self.decode.reset_mock()

    def test_file_validates_format_and_uses_pcm_decision(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(self.backend, "transcribe_pcm16") as pcm:
            path = Path(root) / "take.wav"
            path.write_bytes(b"not a WAV")
            with self.assertRaises(ValueError):
                self.backend.transcribe_file(str(path), None)
            write_wav(path, [1] * 2400, 48000)
            with self.assertRaises(ValueError):
                self.backend.transcribe_file(str(path), None)
            pcm.assert_not_called()
            write_wav(path, [1] * 2400)
            self.backend.transcribe_file(str(path), "en")
            self.assertTrue(pcm.call_args.args == (struct.pack("<h", 1) * 2400, "en"))


class BackendLoadTests(unittest.TestCase):
    def exercise(self, backend, decode):
        backend.load()
        backend.activity.load.assert_called_once_with()
        self.assertEqual(decode.call_count, 0)
        backend.activity.chunks.return_value = []
        with mock.patch.object(speech_backends, "_float_audio", return_value=[0] * 16000) as convert:
            backend.warm_up()
            self.assertTrue(convert.call_args.args[0] == speech_backends.warm_up_pcm())
        self.assertEqual(backend.activity.chunks.call_count, 1)
        self.assertEqual(len(decode.call_args.args[0]), 16000)
        self.assertEqual(decode.call_args.kwargs["language"], "en")
        backend.activity.chunks.return_value = [(0, 2400)]
        with mock.patch.dict("sys.modules", {"numpy": mock.MagicMock()}):
            result = backend.transcribe_pcm16(bytes(4800), None)
        self.assertTrue(result == speech_backends.TranscriptionResult("testing", "en"))
        self.assertEqual(decode.call_count, 2)
        backend.unload()
        backend.activity.unload.assert_called_once_with()

    def test_mlx_loads_once_and_decodes_segments_not_unfiltered_text(self):
        mx, holder = mock.Mock(), mock.Mock()
        decode = mock.Mock(return_value={"text": "unfiltered", "language": "en", "segments": [
            {"text": " x", "compression_ratio": 12.5, "seek": 0},
            {"text": " testing", "compression_ratio": 1.0, "seek": 0},
            {"text": " testing.", "compression_ratio": 1.0, "seek": 200},
        ]})
        library = SimpleNamespace(ModelHolder=holder, transcribe=decode)
        with mock.patch.dict("sys.modules", {"mlx": SimpleNamespace(core=mx), "mlx.core": mx,
                                             "mlx_whisper.transcribe": library}):
            self.exercise(speech_backends.MlxBackend("model", mock.Mock()), decode)
        holder.get_model.assert_called_once_with("model", mx.float16)
        mx.clear_cache.assert_called_once_with()
        self.assertEqual(decode.call_args.kwargs, {
            "language": None, "path_or_hf_repo": "model", "condition_on_previous_text": False,
        })

    def test_faster_whisper_reuses_the_model_and_consumes_lazy_warm_up(self):
        consumed = []

        def segments():
            consumed.append(True)
            yield SimpleNamespace(text=" test", compression_ratio=1.0, seek=0)
            yield SimpleNamespace(text=" x", compression_ratio=12.5, seek=0)
            yield SimpleNamespace(text="ing", compression_ratio=1.0, seek=0)
            yield SimpleNamespace(text=" testing.", compression_ratio=1.0, seek=200)

        library = mock.Mock()
        decode = library.WhisperModel.return_value.transcribe
        decode.side_effect = lambda *a, **kw: (segments(), SimpleNamespace(language="en"))
        with mock.patch.dict("sys.modules", {"faster_whisper": library}):
            self.exercise(speech_backends.FasterWhisperBackend("model", mock.Mock()), decode)
        library.WhisperModel.assert_called_once_with("model", device="cpu", compute_type="int8")
        self.assertEqual(len(consumed), 2)
        self.assertEqual(decode.call_args.kwargs, {
            "language": None, "beam_size": 1, "condition_on_previous_text": False,
        })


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
