"""Keeps over a restart what the bridge learned while music played, and could not simply ask for again.

Which edition of a song plays, how a playlist begins (so that the song after its end is known), and playlist
names. A small file beside the state file. It is only a help: a damaged or old one is left out, never an error.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .context_cache import PlaylistNameCache
from .context_starts import ContextStarts
from .editions import Editions


logger = logging.getLogger(__name__)

FORMAT = 1
SAVE_EVERY_SECONDS = 60.0
# All sections are bounded, and together stay far below this.
MOST_BYTES = 2_000_000


class Learned:
    def __init__(
        self, state_path: str, editions: Editions, starts: ContextStarts, names: PlaylistNameCache,
        *, clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(state_path).with_name("learned.json")
        self._parts = {"editions": editions, "starts": starts, "names": names}
        self._clock = clock
        self._saved: str | None = None
        self._task: asyncio.Task[None] | None = None

    def load(self) -> None:
        try:
            if self._path.stat().st_size > MOST_BYTES:
                raise ValueError("too large")
            content = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(content, dict) or content.get("format") != FORMAT:
                raise ValueError("another format")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logger.warning("What was learned before the restart cannot be read: %s", type(exc).__name__)
            return
        for name, part in self._parts.items():
            try:
                part.restore(content.get(name) or {}, self._clock())
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                logger.warning("Left out what was learned about %s: %s", name, type(exc).__name__)
        self._saved = self._mark(self._content())

    def _content(self) -> dict[str, Any]:
        now = self._clock()
        return {"format": FORMAT} | {name: part.remember(now) for name, part in self._parts.items()}

    @staticmethod
    def _mark(content: dict[str, Any]) -> str:
        """Without the times, which are no reason to write."""
        bare = {
            name: {key: {k: v for k, v in entry.items() if k != "at"} for key, entry in part.items()}
            for name, part in content.items()
            if isinstance(part, dict)
        }
        return hashlib.sha256(json.dumps(bare, sort_keys=True).encode()).hexdigest()

    async def save(self) -> bool:
        content = self._content()
        mark = self._mark(content)
        if mark == self._saved:
            return False
        try:
            await asyncio.to_thread(self._write, content)
        except OSError as exc:
            logger.warning("What was learned cannot be saved: %s", type(exc).__name__)
            return False
        self._saved = mark
        return True

    def _write(self, content: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        beside = self._path.with_suffix(".json.tmp")
        beside.write_text(json.dumps(content, separators=(",", ":")), encoding="utf-8")
        beside.replace(self._path)

    def start(self) -> None:
        self.load()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})
            self._task = None
        await self.save()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(SAVE_EVERY_SECONDS)
            await self.save()

