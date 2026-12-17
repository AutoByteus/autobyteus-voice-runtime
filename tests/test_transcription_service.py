import struct
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from speech_backends import warm_up_pcm
from transcription_service import Busy, TranscriptionService


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock()
        self.timer = Mock(side_effect=lambda seconds, callback: Mock(fire=callback))
        self.service = TranscriptionService(self.backend, self.timer)

    def test_cdd_65_db_with_pauses_reaches_backend(self):
        # CDD voice recognition: 90 dB SPL corresponds to RMS 2500.
        # Two seconds at 65 dB with 1.5 s quiet on each side: whole-clip RMS 89.
        level = round(2500 * 10 ** ((65 - 90) / 20))
        cycle = struct.pack("<h", level) * 40 + struct.pack("<h", -level) * 40
        pause = bytes(24000 * 2)
        pcm = pause + cycle * 400 + pause
        self.backend.warm_up.assert_called_once_with()
        self.service.transcribe(pcm, "en")
        self.assertEqual(self.backend.transcribe_pcm16.call_count, 1)
        data, language = self.backend.transcribe_pcm16.call_args.args
        self.assertTrue(data == pcm)
        self.assertEqual(language, "en")

    def test_idle_only_after_last_request_and_reload(self):
        self.assertEqual(self.timer.call_args.args[0], 1800)
        first = self.service.idle
        result = self.service.transcribe(bytes(6000), None)
        self.assertIs(result, self.backend.transcribe_pcm16.return_value)
        first.fire()
        self.backend.unload.assert_not_called()
        self.service.idle.fire()
        self.backend.unload.assert_called_once()
        data = warm_up_pcm()
        self.service.transcribe(data, "zh")
        self.assertEqual(self.backend.load.call_count, 2)
        self.assertEqual(self.backend.warm_up.call_count, 2)
        self.assertTrue(self.backend.transcribe_pcm16.call_args.args == (data, "zh"))
        self.service.transcribe(data, "de")
        self.assertTrue(self.backend.transcribe_pcm16.call_args.args == (data, None))

    def test_one_active_four_wait_fifo_and_release_on_error(self):
        entered = []
        gate = threading.Event()

        def run(data, language):
            entered.append(data[0])
            if len(entered) == 1:
                gate.wait(5)
                raise ValueError()

        self.backend.transcribe_pcm16.side_effect = run
        with ThreadPoolExecutor(max_workers=5) as pool:
            jobs = []
            try:
                for i in range(5):
                    jobs.append(pool.submit(self.service.transcribe, bytes([i, 1]) * 3000, None))
                    end = time.monotonic() + 3
                    while len(self.service.queue) < i + 1 and time.monotonic() < end:
                        time.sleep(.005)
                with self.assertRaises(Busy):
                    self.service.transcribe(b"", None)
                self.assertEqual(entered, [0])
            finally:
                gate.set()
            with self.assertRaises(ValueError):
                jobs[0].result()
            for job in jobs[1:]:
                job.result()
        self.assertEqual(entered, list(range(5)))
