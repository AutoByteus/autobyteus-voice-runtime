import importlib.util
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from speech_activity import MAX_CHUNK_SECONDS, SpeechActivity, _group, _padded, _segments


def chunks(scores, length=None):
    if length is None:
        length = len(scores) * 512
    return _group(_padded(_segments(scores, length), length))


class ChunkTests(unittest.TestCase):
    def test_padding_is_in_samples_and_mid_take_silence_is_kept(self):
        scores = [0.0] * 20 + [0.5] + [0.0] * 80 + [0.6] + [0.0] * 80
        self.assertEqual(chunks(scores), [(20 * 512 - 6400, 102 * 512 + 6400)])

    def test_silence_requires_two_seconds_and_pad_stays_in_clip(self):
        scores = [0.5] + [0.35] * 2 + [0.34] * 63
        self.assertEqual(chunks(scores), [(0, len(scores) * 512)])
        self.assertEqual(chunks(scores + [0.0]), [(0, 3 * 512 + 6400)])
        self.assertEqual(chunks([0.49, 0.6], 512), [])

    def test_padding_window_cannot_reopen_a_finished_segment(self):
        scores = [0.6] + [0.0] * 80
        self.assertEqual(chunks(scores + [0.6], len(scores) * 512), [(0, 512 + 6400)])

    def test_last_dip_over_98_ms_is_used_and_neighboring_pads_meet(self):
        scores = [0.6] * 900
        scores[300:309] = [0.0] * 9
        scores[500:505] = [0.34] * 5  # first-to-last low window: 128 ms
        scores[700:704] = [0.34] * 4  # only 96 ms
        length = len(scores) * 512
        self.assertEqual(_segments(scores, length), [(0, 500 * 512), (505 * 512, length)])
        middle = (500 + 505) * 256
        self.assertEqual(chunks(scores), [(0, middle), (middle, length)])

    def test_limit_during_a_pause_waits_for_speech_to_resume(self):
        scores = [0.6] * 760 + [0.2] * 50 + [0.6] * 200
        self.assertEqual(chunks(scores), [
            (0, 760 * 512 + 6400), (810 * 512 - 6400, len(scores) * 512),
        ])

    def test_forced_cuts_touch_without_dropping_or_repeating_a_sample(self):
        scores = [0.6] * 2500
        length = len(scores) * 512 - 73
        ranges = chunks(scores, length)
        self.assertEqual(MAX_CHUNK_SECONDS, 26)
        self.assertEqual(len(ranges), 4)
        self.assertEqual(ranges[0], (0, (787 + 788) * 256))
        last = 0
        for start, end in ranges:
            self.assertEqual(start, last)
            self.assertTrue(0 < end - start <= 26 * 16000)
            last = end
        self.assertEqual(last, length)

    def test_grouping_keeps_order_and_accepts_exact_limit(self):
        limit = 26 * 16000
        segments = [(10, 40), (60, 75), (90, 10 + limit), (limit + 10, limit + 11), (limit + 80, limit + 90)]
        self.assertEqual(_group(segments), [(10, limit + 10), (limit + 10, limit + 90)])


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
            self.assertEqual(detector.chunks(audio), [])
            self.assertTrue(np.array_equal(audio, original))
