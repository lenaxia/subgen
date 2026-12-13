"""Process-wide liveness watchdog.

The only reliable defense against a wedge that freezes all threads while
the HTTP responder still answers probes (production: a stalled Whisper
model download froze the process for 9h; kubelet probes kept returning
200, so k8s never restarted it). Components touch() the heartbeat during
long work — the worker loop, the transcription progress callback, the
pipeline's translation batches, the hardsub frame loop — and a watchdog
thread exits the process (os._exit(1)) when nothing has touched it for
`timeout_s`. Kubernetes restarts the container; the queue state is
persisted, so the restart is safe and self-healing.

timeout_s=0 disables the watchdog entirely.
"""

import logging
import os
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class Heartbeat:
    def __init__(
        self,
        timeout_s: float = 1800.0,
        clock: Optional[Callable[[], float]] = None,
        _exit: Callable[[int], None] = os._exit,
        poll_s: float = 30.0,
    ):
        """timeout_s: max silent stretch any component may go without a
        touch. poll_s: watchdog check interval. clock/_exit injectable for
        tests."""
        self._timeout_s = timeout_s
        self._clock = clock or time.monotonic
        self._exit = _exit
        self._poll_s = poll_s
        self._last_touch = self._clock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def touch(self) -> None:
        """Record liveness. Cheap (monotonic clock + lock) — safe to call
        from any thread, as often as every frame."""
        with self._lock:
            self._last_touch = self._clock()

    def _check(self) -> None:
        with self._lock:
            stale = self._clock() - self._last_touch
        if self._timeout_s > 0 and stale > self._timeout_s:
            logger.critical(
                "Watchdog: no heartbeat for %.0fs (limit %.0fs) — exiting for restart",
                stale,
                self._timeout_s,
            )
            self._exit(1)

    def start(self) -> None:
        if self._timeout_s <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="watchdog", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._poll_s):
            self._check()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
