import math
import shutil
import socket
import struct
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional


_ORIGINAL_GETADDRINFO = socket.getaddrinfo


def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == socket.AF_UNSPEC:
        family = socket.AF_INET
    return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)


def normalize_language_mode(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    lowered = value.strip().lower()
    if lowered == "auto":
        return None
    if lowered in {"en", "zh"}:
        return lowered
    return None


TOO_SHORT_SECONDS = 0.15
NO_SPEECH_ABOVE = 0.65
REPETITION_ABOVE = 2.4


def spoken_text(segments: Iterable[tuple[str, float, float]]) -> str:
    """Whisper supplies its own word spacing, including across segments."""
    return "".join(
        text for text, no_speech, compression in segments
        if no_speech <= NO_SPEECH_ABOVE and compression <= REPETITION_ABOVE
    ).strip()


@dataclass
class TranscriptionResult:
    text: str
    detected_language: Optional[str]


class Backend:
    def load(self) -> None:
        raise NotImplementedError

    def unload(self) -> None:
        raise NotImplementedError

    def transcribe_pcm16(self, pcm: bytes, language_mode: Optional[str]) -> TranscriptionResult:
        if len(pcm) < TOO_SHORT_SECONDS * 32000:
            return TranscriptionResult("", None)

        import numpy as np

        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        return self._transcribe_audio(audio, language_mode)

    def transcribe_file(self, audio_path: str, language_mode: Optional[str]) -> TranscriptionResult:
        with wave.open(audio_path, "rb") as wav:
            if wav.getnframes() < TOO_SHORT_SECONDS * wav.getframerate():
                return TranscriptionResult("", None)
        return self._transcribe_audio(audio_path, language_mode)

    def _transcribe_audio(self, audio: Any, language_mode: Optional[str]) -> TranscriptionResult:
        raise NotImplementedError


def prepare_model_install(model_path: str, model_source_repo: str, model_source_revision: Optional[str]) -> None:
    from huggingface_hub import snapshot_download  # type: ignore

    model_dir = Path(model_path)
    model_dir.mkdir(parents=True, exist_ok=True)
    socket.getaddrinfo = _ipv4_only_getaddrinfo
    try:
        snapshot_download(
            repo_id=model_source_repo,
            local_dir=str(model_dir),
            local_dir_use_symlinks=False,
            revision=model_source_revision,
        )
    finally:
        socket.getaddrinfo = _ORIGINAL_GETADDRINFO
    shutil.rmtree(model_dir / ".cache", ignore_errors=True)


class MlxBackend(Backend):
    def __init__(self, model_path: str):
        self.model_path = model_path
        self._transcribe = None

    def load(self) -> None:
        # mlx-whisper loads the model inside its first `transcribe` call (its own cache, keyed by the model path);
        # the warm-up transcription is that call, so requests after it reuse the loaded model.
        from mlx_whisper import transcribe  # type: ignore

        self._transcribe = transcribe

    def unload(self) -> None:
        # mlx-whisper 0.4.3 holds the weights outside the transcribe function.
        import gc
        import mlx.core as mx
        from mlx_whisper.transcribe import ModelHolder

        ModelHolder.model = ModelHolder.model_path = None
        self._transcribe = None
        gc.collect()
        mx.clear_cache()

    def _transcribe_audio(self, audio: Any, language_mode: Optional[str]) -> TranscriptionResult:
        transcribe = self._transcribe
        kwargs: dict[str, Any] = {
            "path_or_hf_repo": self.model_path,
        }
        if language_mode:
            kwargs["language"] = language_mode
        result = transcribe(audio, **kwargs)
        text = spoken_text(
            (s["text"], s["no_speech_prob"], s["compression_ratio"]) for s in result["segments"]
        )
        return TranscriptionResult(text, result.get("language") if text else None)


class FasterWhisperBackend(Backend):
    def __init__(self, model_path: str):
        self.model_path = model_path
        self._model = None

    def load(self) -> None:
        from faster_whisper import WhisperModel  # type: ignore

        self._model = WhisperModel(
            self.model_path,
            device="cpu",
            compute_type="int8",
        )

    def unload(self) -> None:
        self._model = None

    def _transcribe_audio(self, audio: Any, language_mode: Optional[str]) -> TranscriptionResult:
        segments, info = self._model.transcribe(
            audio,
            language=language_mode,
            beam_size=1,
            condition_on_previous_text=False,
        )
        text = spoken_text((s.text, s.no_speech_prob, s.compression_ratio) for s in segments)
        return TranscriptionResult(text, info.language if text else None)


def build_backend(kind: str, model_path: str) -> Backend:
    if kind == "mlx":
        return MlxBackend(model_path)
    if kind == "faster-whisper":
        return FasterWhisperBackend(model_path)
    raise ValueError(f"Unsupported backend kind: {kind}")


class ModelFolderNotFoundError(Exception):
    def __init__(self, model_path: str):
        super().__init__(f"model folder not found: {model_path}")


def warm_up_pcm() -> bytes:
    """A 1 s, 440 Hz, 16 kHz mono PCM16 tone for the first model call."""
    sample_rate = 16000
    samples = (int(10000 * math.sin(2.0 * math.pi * 440.0 * index / sample_rate)) for index in range(sample_rate))
    return b"".join(struct.pack("<h", sample) for sample in samples)


def write_warm_up_clip(directory: str) -> str:
    path = str(Path(directory) / "warm-up.wav")
    with wave.open(path, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(warm_up_pcm())
    return path
