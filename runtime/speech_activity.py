"""Silero VAD v6, adapted from faster-whisper 1.2.1 vad.py (MIT).

See THIRD_PARTY_NOTICES.md for the SYSTRAN and Silero Team notices.
"""
from pathlib import Path
from typing import Iterable


MAX_CHUNK_SECONDS = 26
MAX_CHUNK_SAMPLES = MAX_CHUNK_SECONDS * 16_000
WINDOW = 512
CONTEXT = 64
THRESHOLD = 0.5
NEG_THRESHOLD = 0.35
MIN_SILENCE = 32_000  # 2 s at 16 kHz
SPEECH_PAD = 6_400  # 400 ms
MIN_DIP = 1_568  # 98 ms
# Leave room for both pads and the window that crosses the limit.
MAX_SPEECH = MAX_CHUNK_SAMPLES - 2 * SPEECH_PAD - WINDOW

SampleRange = tuple[int, int]


def _segments(probabilities, length: int) -> list[SampleRange]:
    """End speech on prolonged silence; split long stretches at the last usable dip."""
    segments = []
    start = silence = dip = resume = None
    for i, probability in enumerate(probabilities):
        position = i * WINDOW
        if start is None:
            # A padding-only window cannot start or reopen speech.
            if position < length and probability >= THRESHOLD:
                start = position
            continue

        if probability >= THRESHOLD:
            if dip is not None and resume is None:
                resume = position
            silence = None

        if position - start > MAX_SPEECH:
            # Without a dip, force a cut here and let the next window start again.
            segments.append((start, position if dip is None else dip))
            start = resume
            silence = dip = resume = None
            if start is None:
                continue

        if probability < NEG_THRESHOLD:
            if silence is None:
                silence = position
            duration = position - silence
            if duration >= MIN_SILENCE:
                segments.append((start, silence))
                start = silence = dip = resume = None
            elif duration > MIN_DIP:
                dip, resume = silence, None

    if start is not None and start < length:
        segments.append((start, length))
    return segments


def _padded(segments: list[SampleRange], length: int) -> Iterable[SampleRange]:
    """Split short gaps at the midpoint so adjacent pads never repeat samples."""
    for i, (start, end) in enumerate(segments):
        left = (segments[i - 1][1] + start) // 2 if i else 0
        right = (end + segments[i + 1][0]) // 2 if i + 1 < len(segments) else length
        yield max(start - SPEECH_PAD, left), min(end + SPEECH_PAD, right)


def _group(segments: Iterable[SampleRange]) -> list[SampleRange]:
    """Keep intervening pauses whenever the entire range fits in one decode."""
    chunks = []
    for start, end in segments:
        if chunks and end - chunks[-1][0] <= MAX_CHUNK_SAMPLES:
            chunks[-1] = (chunks[-1][0], end)
        else:
            chunks.append((start, end))
    return chunks


class SpeechActivity:
    def __init__(self):
        self._session = None

    def load(self) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.inter_op_num_threads = options.intra_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        options.log_severity_level = 4
        model = Path(__file__).with_name("silero_vad_v6.onnx")
        self._session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])

    def unload(self) -> None:
        self._session = None

    def chunks(self, audio) -> list[SampleRange]:
        """Return half-open sample indices in mono float32 audio at 16 kHz."""
        import numpy as np

        # Match faster-whisper's final padded window, even on an exact boundary.
        windows = np.pad(audio, (0, WINDOW - len(audio) % WINDOW)).reshape(-1, WINDOW)
        context = np.roll(windows[:, -CONTEXT:], 1, axis=0)
        context[0] = 0
        windows[-1, -CONTEXT:] = 0
        inputs = np.concatenate((context, windows), axis=1)

        # Recurrent state spans batches of one recording, never two recordings.
        h = np.zeros((1, 1, 128), dtype=np.float32)
        c = np.zeros_like(h)
        outputs = []
        batch_size = 10_000
        for offset in range(0, len(inputs), batch_size):
            batch = inputs[offset:offset + batch_size]
            probabilities, h, c = self._session.run(None, {"input": batch, "h": h, "c": c})
            outputs.append(probabilities)
        segments = _segments(np.concatenate(outputs).reshape(-1), len(audio))
        return _group(_padded(segments, len(audio)))
