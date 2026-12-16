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

    def test_idle_only_after_last_request_and_reload(self):
        self.assertEqual(self.timer.call_args.args[0], 1800)
        first = self.service.idle
        self.assertEqual(self.service.transcribe(bytes(6000), None).text, "")
        first.fire()
        self.backend.unload.assert_not_called()
        self.service.idle.fire()
        self.backend.unload.assert_called_once()
        data = warm_up_pcm()
        self.service.transcribe(data, "zh")
        self.assertEqual(self.backend.load.call_count, 2)
        self.backend.transcribe_pcm16.assert_called_with(data, "zh")
        self.service.transcribe(data, "de")
        self.backend.transcribe_pcm16.assert_called_with(data, None)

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
