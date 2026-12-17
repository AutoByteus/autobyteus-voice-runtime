import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from speech_activity import SpeechActivity, _span


class SpanTests(unittest.TestCase):
    def test_padding_is_in_samples_and_mid_take_silence_is_kept(self):
        # Two one-window regions separated by more than two seconds.
        scores = [0.0] * 20 + [0.5] + [0.0] * 80 + [0.6] + [0.0] * 80
        self.assertEqual(_span(scores, len(scores) * 512), (20 * 512 - 6400, 102 * 512 + 6400))

    def test_silence_requires_two_seconds_and_pad_stays_in_clip(self):
        scores = [0.5] + [0.35] * 2 + [0.34] * 63
        self.assertEqual(_span(scores, len(scores) * 512), (0, len(scores) * 512))
        scores.append(0.0)
        self.assertEqual(_span(scores, len(scores) * 512), (0, 3 * 512 + 6400))
        self.assertIsNone(_span([0.49, 0.6], 512))  # final padding alone is not speech

    def test_padding_window_cannot_reopen_a_finished_span(self):
        scores = [0.6] + [0.0] * 80
        length = len(scores) * 512
        self.assertEqual(_span(scores + [0.6], length), (0, 512 + 6400))


@unittest.skipUnless(importlib.util.find_spec("onnxruntime"), "requires runtime dependencies")
class DetectorTests(unittest.TestCase):
    def test_bundled_model_rejects_zeros_and_white_noise_without_changing_samples(self):
        import numpy as np

        detector = SpeechActivity()
        detector.load()
        self.addCleanup(detector.unload)
        rng = np.random.default_rng(9)
        for audio in [np.zeros(32000, dtype=np.float32),
                      rng.normal(0, 150 / 32768, 160000).astype(np.float32)]:
            original = audio.copy()
            self.assertIsNone(detector.span(audio))
            self.assertTrue(np.array_equal(audio, original))
