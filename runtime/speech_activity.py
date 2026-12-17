"""Silero VAD v6, adapted from faster-whisper 1.2.1 vad.py (MIT).

See THIRD_PARTY_NOTICES.md for the SYSTRAN and Silero Team notices.
"""
from pathlib import Path
from typing import Optional


WINDOW = 512
CONTEXT = 64
THRESHOLD = 0.5
NEG_THRESHOLD = 0.35
MIN_SILENCE = 32_000  # 2 s at 16 kHz
SPEECH_PAD = 6_400  # 400 ms


def _span(probabilities, length: int) -> Optional[tuple[int, int]]:
    """First start to last end, retaining pauses between speech regions."""
    first = end = silence = None
    for i, probability in enumerate(probabilities):
        position = i * WINDOW
        if probability >= THRESHOLD:
            if first is None:
                if position >= length:
                    return None  # only the final padding window fired
                first = position
            silence = end = None
        elif probability < NEG_THRESHOLD and first is not None and end is None:
            if silence is None:
                silence = position
            elif position - silence >= MIN_SILENCE:
                end = silence

    if first is None:
        return None
    return max(0, first - SPEECH_PAD), length if end is None else min(length, end + SPEECH_PAD)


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

    def span(self, audio) -> Optional[tuple[int, int]]:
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
        return _span(np.concatenate(outputs).reshape(-1), len(audio))
