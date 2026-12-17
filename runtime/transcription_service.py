"""One warmed backend; FIFO admission is independent of request threads."""
from collections import deque
from threading import Condition

from speech_backends import normalize_language_mode, warm_up_pcm


class Busy(Exception):
    pass


class TranscriptionService:
    def __init__(self, backend, timer):
        self.backend = backend
        self.timer = timer
        self.condition = Condition()
        self.queue = deque()
        self.idle = None
        self.loaded = False
        self._load()
        self._schedule_release()

    def _load(self):
        if not self.loaded:
            self.backend.load()
            self.backend.transcribe_pcm16(warm_up_pcm(), "en")
            self.loaded = True

    def _schedule_release(self):
        def release():
            with self.condition:
                if self.idle is alarm:
                    self.backend.unload()
                    self.loaded = False
                    self.idle = None

        alarm = self.timer(30 * 60, release)
        self.idle = alarm
        alarm.daemon = True
        alarm.start()

    def transcribe(self, pcm, language):
        turn = object()
        with self.condition:
            if len(self.queue) >= 5:  # includes the active request
                raise Busy()
            self.queue.append(turn)
            if self.idle:
                self.idle.cancel()
                self.idle = None
            self.condition.wait_for(lambda: self.queue[0] is turn)
        try:
            self._load()
            return self.backend.transcribe_pcm16(pcm, normalize_language_mode(language))
        finally:
            with self.condition:
                self.queue.popleft()
                if self.queue:
                    self.condition.notify_all()
                else:
                    self._schedule_release()
