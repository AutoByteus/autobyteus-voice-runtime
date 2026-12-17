import math
import shutil
import socket
import struct
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from speech_activity import SpeechActivity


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
MODEL_MARGIN_SECONDS = 1.0
REPETITION_ABOVE = 2.4


Segment = tuple[str, float]
Segments = Iterable[Segment]


def _keep(segment: Segment) -> bool:
    _, compression = segment
    return compression <= REPETITION_ABOVE


def spoken_text(segments: Segments) -> str:
    """Whisper supplies its own word spacing, including across segments."""
    return "".join(text for text, _ in filter(_keep, segments)).strip()


def _float_audio(pcm: bytes):
    import numpy as np

    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


@dataclass
class TranscriptionResult:
    text: str
    detected_language: Optional[str]


class Backend:
    def __init__(self, model_path: str, activity: SpeechActivity):
        self.model_path = model_path
        self.activity = activity

    def load(self) -> None:
        self.activity.load()
        self._load_model()

    def unload(self) -> None:
        self._unload_model()
        self.activity.unload()

    def warm_up(self) -> None:
        # The tone is not speech. Exercise both engines independently, including lazy decoding.
        tone = _float_audio(warm_up_pcm())
        self.activity.chunks(tone)
        segments, _ = self._transcribe_audio(tone, "en")
        for _ in segments:
            pass

    def transcribe_pcm16(self, pcm: bytes, language_mode: Optional[str]) -> TranscriptionResult:
        if len(pcm) < TOO_SHORT_SECONDS * 32000:
            return TranscriptionResult("", None)

        audio = _float_audio(pcm)
        chunks = self.activity.chunks(audio)
        if not chunks:
            return TranscriptionResult("", None)

        import numpy as np

        decoded = []
        for start, end in chunks:
            padded = np.pad(audio[start:end], int(MODEL_MARGIN_SECONDS * 16000))
            segments, language = self._transcribe_audio(padded, language_mode)
            # Finish a lazy decode before starting the next one.
            decoded.append((list(segments), language))

        text = spoken_text(segment for segments, _ in decoded for segment in segments)
        if not text:
            return TranscriptionResult("", None)
        first_language = language_mode or next(
            language for segments, language in decoded if any(map(_keep, segments))
        )
        return TranscriptionResult(text, first_language)

    def transcribe_file(self, audio_path: str, language_mode: Optional[str]) -> TranscriptionResult:
        try:
            with wave.open(audio_path, "rb") as wav:
                if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16000, 1, 2):
                    raise ValueError("Expected a 16 kHz mono PCM16 WAV.")
                pcm = wav.readframes(wav.getnframes())
        except (wave.Error, EOFError) as error:
            raise ValueError("Expected a 16 kHz mono PCM16 WAV.") from error
        return self.transcribe_pcm16(pcm, language_mode)

    def _load_model(self) -> None:
        raise NotImplementedError

    def _unload_model(self) -> None:
        raise NotImplementedError

    def _transcribe_audio(self, audio: Any, language_mode: Optional[str]) -> tuple[Segments, Optional[str]]:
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
    def _load_model(self) -> None:
        import mlx.core as mx
        from mlx_whisper.transcribe import ModelHolder, transcribe

        # Populate the same cache mlx-whisper 0.4.3 consults on every decode.
        ModelHolder.get_model(self.model_path, mx.float16)
        self._transcribe = transcribe

    def _unload_model(self) -> None:
        import gc
        import mlx.core as mx
        from mlx_whisper.transcribe import ModelHolder

        ModelHolder.model = ModelHolder.model_path = None
        self._transcribe = None
        gc.collect()
        mx.clear_cache()

    def _transcribe_audio(self, audio: Any, language_mode: Optional[str]) -> tuple[Segments, Optional[str]]:
        result = self._transcribe(
            audio, path_or_hf_repo=self.model_path, language=language_mode, condition_on_previous_text=False,
        )
        segments = ((s["text"], s["compression_ratio"]) for s in result["segments"])
        return segments, result.get("language")


class FasterWhisperBackend(Backend):
    def _load_model(self) -> None:
        from faster_whisper import WhisperModel

        self._model = WhisperModel(self.model_path, device="cpu", compute_type="int8")

    def _unload_model(self) -> None:
        self._model = None

    def _transcribe_audio(self, audio: Any, language_mode: Optional[str]) -> tuple[Segments, Optional[str]]:
        segments, info = self._model.transcribe(
            audio, language=language_mode, beam_size=1, condition_on_previous_text=False,
        )
        return ((s.text, s.compression_ratio) for s in segments), info.language


def build_backend(kind: str, model_path: str) -> Backend:
    if kind == "mlx":
        return MlxBackend(model_path, SpeechActivity())
    if kind == "faster-whisper":
        return FasterWhisperBackend(model_path, SpeechActivity())
    raise ValueError(f"Unsupported backend kind: {kind}")


class ModelFolderNotFoundError(Exception):
    def __init__(self, model_path: str):
        super().__init__(f"model folder not found: {model_path}")


def warm_up_pcm() -> bytes:
    """A 1 s, 440 Hz, 16 kHz mono PCM16 tone for the first model call."""
    sample_rate = 16000
    samples = (int(10000 * math.sin(2.0 * math.pi * 440.0 * index / sample_rate)) for index in range(sample_rate))
    return b"".join(struct.pack("<h", sample) for sample in samples)
