"""One warm process that draws the pictures of covers (app/cover_worker.py).

Starting Python costs a noticeable part of a drawing, so the process stays for the next cover. It is killed
when a cover takes too long or nobody wants it any more, and replaced when it ends, holds much memory or has
made many covers. After a long time without a cover it is ended, and the next one starts it again.
"""

import asyncio
import json
import logging
import os
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .cover_worker import MAX_BYTES, pack_bundle


logger = logging.getLogger(__name__)

IDLE_SECONDS = 900.0
MAX_COVERS = 500
MAX_MEGABYTES = 256
# No picture is near this. A longer one means that the process answers nonsense.
MAX_PICTURE_BYTES = 1_000_000

# The description of a picture, its file, and the kind of the cover when that is known already.
Show = Callable[[dict[str, Any], bytes, str | None], None]


class PicturesUnavailable(RuntimeError):
    """There are no pictures for this cover. The message is safe to show."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class _Ended(Exception):
    """The process is gone, or does not speak the protocol."""


class _Worker:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.covers = 0
        self.last_words = b""
        self._listening = asyncio.create_task(self._listen())

    async def _listen(self) -> None:
        """An unread pipe would stop the process when it is full."""
        while words := await self.process.stderr.read(4096):
            self.last_words = (self.last_words + words)[-2000:]

    async def end(self) -> None:
        with suppress(ProcessLookupError):
            self.process.kill()
        await self.process.wait()
        self._listening.cancel()
        # Closed now, not when Python gets around to it.
        self.process._transport.close()


class CoverProcess:
    """Draws one cover at a time. The caller takes care that nobody asks for a second one meanwhile."""

    def __init__(self, *, idle_seconds: float = IDLE_SECONDS) -> None:
        self._idle_seconds = idle_seconds
        self._starting: asyncio.Task[_Worker] | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._ending: set[asyncio.Task[None]] = set()
        self.starts = 0
        self.peak_megabytes = 0

    @property
    def running(self) -> bool:
        return self._starting is not None

    def warm(self) -> None:
        """Start it now, if it does not run, because a cover will come."""
        if self._starting is None:
            self._starting = asyncio.create_task(self._start())
            # A failure is told to the one who draws.
            self._starting.add_done_callback(lambda done: done.cancelled() or done.exception())
            self._wait_for_covers()

    async def draw(self, raw: bytes, timeout_seconds: float, show: Show) -> bytes:
        """The bundle. `show` gets each picture as soon as it is done."""
        try:
            async with asyncio.timeout(timeout_seconds):
                try:
                    return await self._draw_once(raw, show)
                except _Ended:
                    # It may have ended long ago, while nobody looked. That is not the fault of this cover.
                    return await self._draw_once(raw, show)
        except _Ended:
            raise PicturesUnavailable("The pictures could not be made from this cover.") from None
        except TimeoutError:
            self._let_go()  # Also when it did not even start.
            raise PicturesUnavailable("Making the pictures took too long.", status_code=503) from None

    async def _draw_once(self, raw: bytes, show: Show) -> bytes:
        self.warm()
        starting = self._starting
        try:
            worker = await asyncio.shield(starting)
        except OSError:
            self._starting = None
            raise
        self._stop_waiting()
        try:
            return await self._ask(worker, raw, show)
        except _Ended as exc:
            words = worker.last_words.decode(errors="replace").strip()[-300:]
            logger.warning("The cover worker ended: %s", words or exc)
            raise

    async def stop(self) -> None:
        self._stop_waiting()
        self._let_go()
        while self._ending:
            # Not gather(): it does not give way when all have ended, and then this loop never ends.
            await asyncio.wait(set(self._ending))

    async def _start(self) -> _Worker:
        environment = {key: os.environ[key] for key in ("PATH", "LANG", "PYTHONPATH") if key in os.environ}
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.cover_worker",
            "--serve",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=Path(__file__).resolve().parents[1],
            env=environment | {"PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.starts += 1
        return _Worker(process)

    async def _ask(self, worker: _Worker, raw: bytes, show: Show) -> bytes:
        clean = False
        try:
            line = await self._exchange(worker, raw, show)
            clean = True
        # uvloop, which uvicorn uses, has a RuntimeError for a pipe whose process has ended.
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, asyncio.IncompleteReadError) as exc:
            raise _Ended(type(exc).__name__) from exc
        finally:
            # Also when the caller was cancelled: half an answer is still in the pipe.
            if not clean:
                self._let_go()
        worker.covers += 1
        self.peak_megabytes = line["peak_mb"]
        if worker.covers >= MAX_COVERS or self.peak_megabytes > MAX_MEGABYTES:
            self._let_go()
        else:
            self._wait_for_covers()
        if "error" in line:
            logger.warning("A cover could not be drawn: %s", line["error"])
            raise PicturesUnavailable("The pictures could not be made from this cover.")
        return line["bundle"]

    @staticmethod
    async def _exchange(worker: _Worker, raw: bytes, show: Show) -> dict[str, Any]:
        requests, answers = worker.process.stdin, worker.process.stdout
        requests.write(json.dumps({"bytes": len(raw)}).encode() + b"\n" + raw)
        await requests.drain()
        pictures, about = {}, {}
        while True:
            line = json.loads(await answers.readline() or "null")
            if not isinstance(line, dict):
                raise ValueError("no answer")
            if "peak_mb" in line:
                return line if "error" in line else line | {"bundle": pack_bundle(about, pictures)}
            if "about" in line:
                about = line["about"]
                continue
            if line["name"] not in MAX_BYTES or not 0 < line["bytes"] <= MAX_PICTURE_BYTES:
                raise ValueError("not a picture")
            payload = await answers.readexactly(line["bytes"])
            pictures[line["name"]] = (line, payload)
            show(line, payload, about.get("kind"))

    def _wait_for_covers(self) -> None:
        self._stop_waiting()
        self._idle = asyncio.get_running_loop().call_later(self._idle_seconds, self._let_go)

    def _stop_waiting(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

    def _let_go(self) -> None:
        """End the process in the background. The next cover gets a new one."""
        self._stop_waiting()
        starting, self._starting = self._starting, None
        if starting is None:
            return

        async def end() -> None:
            with suppress(OSError):
                await (await starting).end()

        task = asyncio.create_task(end())
        self._ending.add(task)
        task.add_done_callback(self._ending.discard)
