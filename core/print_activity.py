"""Run stock jobs through an owned printer's normal print API."""
import logging
import random
import threading
import time

from core.stock_gcode import printable

FIRST_START = (5, 15)
REST = (12, 25)
VISITOR_QUIET = 120
# A stock print someone paused and then left is resumed, as the lab operator would.
STALE_PAUSE = 600
POLL = 5
ACTIVE = ('printing', 'paused')
LOG = logging.getLogger(__name__)


class JobScheduler:
    def __init__(self, stopped, state, start_print, started, *, name, resume_print=None,
                 rest_after_job=True, filenames=None):
        """state() returns (ready, busy, filename) or (ready, busy, filename, paused)."""
        self.stopped = stopped
        self.state = state
        self.start_print = start_print
        self.started = started
        self.resume_print = resume_print
        self.rest_after_job = rest_after_job
        self.filenames = filenames
        self.paused_since = None
        self.rng = random.Random()
        self.current = None
        self.held_until = 0.0
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f'{name}-activity')

    def visitor_active(self):
        self.hold(VISITOR_QUIET)

    def hold(self, seconds):
        with self.lock:
            self.held_until = max(self.held_until, time.monotonic() + seconds)

    def owns(self, filename):
        return self.current is not None and filename == self.current

    def start(self):
        self.thread.start()

    def join(self, timeout=12):
        self.thread.join(timeout)

    def _run(self):
        names = printable() if self.filenames is None else self.filenames
        if not names:
            return
        wake = time.monotonic() + self.rng.uniform(*FIRST_START)
        last = None
        pending = []
        while not self.stopped.wait(POLL):
            now = time.monotonic()
            try:
                ready, busy, filename, *rest = self.state()
                paused = bool(rest and rest[0])
                if not (busy and paused):
                    self.paused_since = None
                elif self.paused_since is None:
                    self.paused_since = now
                if busy and paused and self.resume_print is not None and filename in names:
                    with self.lock:
                        quiet = now >= self.held_until
                    if quiet and now - self.paused_since >= STALE_PAUSE:
                        self.paused_since = None
                        if self.resume_print(filename):
                            LOG.info('Resumed abandoned paused print %s', filename)
                        continue
                if busy:
                    if not self.owns(filename):
                        self.current = None
                        wake = now + self.rng.uniform(*REST)
                    continue
                if self.current is not None and ready:
                    self.current = None
                    wake = now + self.rng.uniform(*REST) if self.rest_after_job else now
                with self.lock:
                    if not ready or now < max(wake, self.held_until):
                        continue
                if not pending:
                    pending = [name for name in names if name != last] or names.copy()
                    self.rng.shuffle(pending)
                name = pending.pop()
                if not self.stopped.is_set() and self.start_print(name):
                    self.current = last = name
                    self.started(name)
                    pending.clear()
                    wake = time.monotonic() + self.rng.uniform(*REST)
                elif not pending:
                    wake = time.monotonic() + self.rng.uniform(*REST)
            except Exception:
                LOG.exception('Automatic print check failed')
                wake = time.monotonic() + POLL
