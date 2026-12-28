"""Ends the process when the bridge no longer works, so that Docker's restart policy starts it again.

Docker restarts a container that ended, but not one that is only unhealthy. A thread watches, because the
event loop itself may be what is stuck.
"""

import asyncio
import faulthandler
import logging
import os
import signal
import time
from collections.abc import Callable
from threading import Event, Thread


logger = logging.getLogger(__name__)

LOOK_SECONDS = 5.0
STUCK_LOOP_SECONDS = 120.0
UNHEALTHY_SECONDS = 120.0
# Then the process ends without having said goodbye.
STOP_SECONDS = 20.0


class Watchdog:
    def __init__(
        self,
        problem: Callable[[], str | None],
        *,
        look_seconds: float = LOOK_SECONDS,
        stuck_loop_seconds: float = STUCK_LOOP_SECONDS,
        unhealthy_seconds: float = UNHEALTHY_SECONDS,
        stop_seconds: float = STOP_SECONDS,
        ask_to_stop: Callable[[], None] = lambda: os.kill(os.getpid(), signal.SIGTERM),
        end: Callable[[int], None] = os._exit,
    ) -> None:
        self._problem = problem
        self._look_seconds = look_seconds
        self._stuck_loop_seconds = stuck_loop_seconds
        self._unhealthy_seconds = unhealthy_seconds
        self._stop_seconds = stop_seconds
        self._ask_to_stop = ask_to_stop
        self._end = end
        self._stopped = Event()
        self._beat_at = self._healthy_at = time.monotonic()
        self._current: str | None = None
        self._beats: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._beat_at = self._healthy_at = time.monotonic()
        self._stopped.clear()
        self._beats = asyncio.create_task(self._beat())
        Thread(target=self._watch, name="watchdog", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        if self._beats is not None:
            self._beats.cancel()

    async def _beat(self) -> None:
        while True:
            now = self._beat_at = time.monotonic()
            try:
                self._current = self._problem()
            except Exception as exc:  # A mistake in the check is no reason to end the bridge.
                logger.exception("The health check failed: %s", exc)
                self._current = None
            if self._current is None:
                self._healthy_at = now
            await asyncio.sleep(self._look_seconds)

    def reason_to_end(self) -> str | None:
        now = time.monotonic()
        if now - self._beat_at > self._stuck_loop_seconds:
            return "event_loop_stuck"
        if self._current is not None and now - self._healthy_at > self._unhealthy_seconds:
            return self._current
        return None

    def _watch(self) -> None:
        last_look = time.monotonic()
        while not self._stopped.wait(self._look_seconds):
            now = time.monotonic()
            if now - last_look > self._look_seconds * 3:
                # The whole computer slept or was busy. The loop gets its time again before it is judged.
                self._beat_at = self._healthy_at = now
            last_look = now
            reason = self.reason_to_end()
            if reason is None:
                continue
            logger.critical("The bridge does not work (%s). It ends now to be started again.", reason)
            if reason == "event_loop_stuck":
                faulthandler.dump_traceback()
            self._ask_to_stop()
            if not self._stopped.wait(self._stop_seconds):
                self._end(1)
            return
