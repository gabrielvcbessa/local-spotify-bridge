"""The pictures of a song for the knob: made ahead, kept on disk, handed out by image id.

One file per cover and recipe holds all four pictures. The work happens in app/cover_worker.py, one cover
at a time, in a process that is stopped when it takes too long.
"""

import asyncio
import logging
import os
import re
import sys
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .cover_worker import RECIPE_VERSION, BadBundle, read_bundle
from .image_fetch import ImageNotAllowed, ImageUnavailable
from .models import PlaybackSnapshot


logger = logging.getLogger(__name__)

IMAGE_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
SONGS_IN_MEMORY = 8
RETRY_AFTER_SECONDS = 60.0
MAX_WAITING = 8
KNOWN_URLS = 200


class PicturesUnavailable(RuntimeError):
    """There are no pictures for this cover. The message is safe to show."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class SongPictures:
    image_id: str
    header: dict[str, Any]
    files: dict[str, bytes]

    def description(self) -> dict[str, Any]:
        """The small JSON per song. Paths carry the version, so a cached picture is never out of date."""
        return {
            "image_id": self.image_id,
            "recipe": self.header["recipe"],
            "kind": self.header["kind"],
            "face": self.header["face"],
            "format": "jpeg",
            "total_bytes": sum(entry["bytes"] for entry in self.header["pictures"]),
            "pictures": {
                entry["name"]: {
                    "path": f"{picture_path(self.image_id, entry['name'])}?v={entry['version']}",
                    "version": entry["version"],
                    "width": entry["width"],
                    "height": entry["height"],
                    "bytes": entry["bytes"],
                }
                for entry in self.header["pictures"]
            },
        }

    def version(self, name: str) -> str:
        return next(entry["version"] for entry in self.header["pictures"] if entry["name"] == name)


def picture_path(image_id: str, name: str) -> str:
    return f"/v1/knob/pictures/{image_id}/{name}.jpg"


def description_path(image_id: str) -> str:
    return f"/v1/knob/pictures/{image_id}.json"


def state_covers(state: PlaybackSnapshot | None) -> dict[str, tuple[str, str] | None]:
    """Image id and address for the current, next and previous song, in the order of their urgency."""
    covers: dict[str, tuple[str, str] | None] = {"current": None, "next": None, "previous": None}
    if state is None:
        return covers
    covers["current"] = _cover(state.album_art_id, state.album_art_url)
    for place, track in (("next", state.next_track), ("previous", state.previous_track)):
        if isinstance(track, dict):
            covers[place] = _cover(track.get("album_art_id"), track.get("album_art_url"))
    return covers


def _cover(image_id: Any, url: Any) -> tuple[str, str] | None:
    if not isinstance(image_id, str) or not isinstance(url, str) or not IMAGE_ID.fullmatch(image_id):
        return None
    return image_id, url


async def run_worker(raw: bytes, timeout_seconds: float) -> bytes:
    environment = {key: os.environ[key] for key in ("PATH", "LANG", "PYTHONPATH") if key in os.environ}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.cover_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=Path(__file__).resolve().parents[1],
        env=environment | {"PYTHONDONTWRITEBYTECODE": "1"},
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            output, errors = await process.communicate(raw)
    except TimeoutError:
        raise PicturesUnavailable("Making the pictures took too long.", status_code=503) from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        logger.warning("The cover worker failed: %s", errors.decode(errors="replace").strip()[-300:])
        raise PicturesUnavailable("The pictures could not be made from this cover.")
    return output


class CoverPictures:
    def __init__(
        self,
        settings: Settings,
        fetch: Callable[[str], Awaitable[bytes]],
        *,
        worker: Callable[[bytes, float], Awaitable[bytes]] = run_worker,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._fetch = fetch
        self._worker = worker
        self._clock = clock
        self._root = Path(settings.data_path).parent / "cover-pictures"
        self._memory: OrderedDict[str, SongPictures] = OrderedDict()
        self._urls: OrderedDict[str, str] = OrderedDict()
        self._failed: dict[str, tuple[float, PicturesUnavailable]] = {}
        self._tasks: dict[str, asyncio.Task[SongPictures]] = {}
        self._one_at_a_time = asyncio.Semaphore(1)
        self._wanted: list[str] = []
        self._ahead: asyncio.Task[None] | None = None
        self._ready_handler: Callable[[str], Awaitable[None]] | None = None
        self.last_seconds: float | None = None

    @property
    def enabled(self) -> bool:
        return self._settings.cover_pictures_enabled

    def set_ready_handler(self, handler: Callable[[str], Awaitable[None]]) -> None:
        """Called when the pictures of a cover became ready, or turned out to be impossible."""
        self._ready_handler = handler

    def state_of(self, image_id: str) -> str:
        """"ready", "failed" (try later) or "preparing"."""
        if image_id in self._memory or self._path(image_id).exists():
            return "ready"
        return "failed" if self._recent_failure(image_id) else "preparing"

    def prepare(self, state: PlaybackSnapshot | None) -> None:
        """Make the pictures for this and the neighbouring songs, without waiting for them."""
        if not self.enabled:
            return
        covers = [cover for cover in state_covers(state).values() if cover is not None]
        for image_id, url in covers:
            self._remember_url(image_id, url)
        # A newer state replaces what an older one still waits for. The cover in work is finished.
        self._wanted = list(dict.fromkeys(image_id for image_id, _ in covers))
        if self._wanted and (self._ahead is None or self._ahead.done()):
            self._ahead = asyncio.create_task(self._work_ahead())

    async def _work_ahead(self) -> None:
        while self._wanted:
            image_id = self._wanted.pop(0)
            try:
                await self.get(image_id)
            except PicturesUnavailable:
                pass  # Remembered and reported by _make.
            except Exception:
                logger.exception("Could not prepare the pictures of a cover")

    async def get(self, image_id: str) -> SongPictures:
        if not self.enabled:
            raise PicturesUnavailable("Song pictures are switched off.", status_code=404)
        if not IMAGE_ID.fullmatch(image_id):
            raise PicturesUnavailable("This is not an image id.", status_code=404)
        song = self._memory.get(image_id)
        if song is not None:
            self._memory.move_to_end(image_id)
            return song
        failure = self._recent_failure(image_id)
        if failure is not None:
            raise PicturesUnavailable(str(failure), status_code=failure.status_code)
        task = self._tasks.get(image_id)
        if task is None:
            if len(self._tasks) >= MAX_WAITING:
                raise PicturesUnavailable("Too many covers are waiting.", status_code=503)
            task = asyncio.create_task(self._load_or_make(image_id))
            self._tasks[image_id] = task
            task.add_done_callback(lambda done: self._finished(image_id, done))
        # The work goes on for the next caller when this one gives up.
        return await asyncio.shield(task)

    def _finished(self, image_id: str, task: asyncio.Task[SongPictures]) -> None:
        self._tasks.pop(image_id, None)
        if not task.cancelled():
            task.exception()  # Also when nobody waits any more.

    async def _load_or_make(self, image_id: str) -> SongPictures:
        song = await asyncio.to_thread(self._read, image_id)
        if song is None:
            try:
                song = await self._make(image_id)
            except PicturesUnavailable as exc:
                self._failed[image_id] = (self._clock(), exc)
                await self._tell(image_id)
                raise
            self._failed.pop(image_id, None)
        self._memory[image_id] = song
        while len(self._memory) > SONGS_IN_MEMORY:
            self._memory.popitem(last=False)
        await self._tell(image_id)
        return song

    async def _make(self, image_id: str) -> SongPictures:
        async with self._one_at_a_time:
            url = self._urls.get(image_id) or f"https://i.scdn.co/image/{image_id}"
            try:
                raw = await self._fetch(url)
            except (ImageNotAllowed, ImageUnavailable) as exc:
                missing = getattr(exc, "status_code", None) == 404
                raise PicturesUnavailable(str(exc), status_code=404 if missing else 502) from exc
            started = self._clock()
            data = await self._worker(raw, self._settings.cover_pictures_timeout_seconds)
            self.last_seconds = round(self._clock() - started, 2)
        try:
            song = SongPictures(image_id, *read_bundle(data))
        except BadBundle as exc:
            raise PicturesUnavailable("The pictures could not be made from this cover.") from exc
        try:
            await asyncio.to_thread(self._write, image_id, data)
        except OSError as exc:
            logger.warning("Could not store the pictures of a cover: %s", exc)
        return song

    async def _tell(self, image_id: str) -> None:
        if self._ready_handler is None:
            return
        try:
            await self._ready_handler(image_id)
        except Exception:
            logger.exception("Could not announce the pictures of a cover")

    async def stop(self) -> None:
        self._wanted = []
        tasks = [task for task in (self._ahead, *self._tasks.values()) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _remember_url(self, image_id: str, url: str) -> None:
        self._urls[image_id] = url
        self._urls.move_to_end(image_id)
        while len(self._urls) > KNOWN_URLS:
            self._urls.popitem(last=False)

    def _recent_failure(self, image_id: str) -> PicturesUnavailable | None:
        now = self._clock()
        self._failed = {key: item for key, item in self._failed.items() if now - item[0] < RETRY_AFTER_SECONDS}
        failed = self._failed.get(image_id)
        return failed[1] if failed else None

    # -- Files. Called in a thread, except for the look at whether one exists.

    def _path(self, image_id: str) -> Path:
        return self._root / f"{image_id}.{RECIPE_VERSION}.bundle"

    def _read(self, image_id: str) -> SongPictures | None:
        path = self._path(image_id)
        try:
            song = SongPictures(image_id, *read_bundle(path.read_bytes()))
            path.touch()
            return song
        except FileNotFoundError:
            return None
        except BadBundle:
            path.unlink(missing_ok=True)
            return None
        except OSError as exc:
            logger.warning("Could not read the pictures of a cover: %s", exc)
            return None

    def _write(self, image_id: str, data: bytes) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._path(image_id)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
        self._prune(keep=path)

    def _prune(self, *, keep: Path) -> None:
        """Remove other recipes, then the covers that were not used for longest."""
        files = []
        for path in self._root.iterdir():
            if not path.name.endswith(f".{RECIPE_VERSION}.bundle"):
                path.unlink(missing_ok=True)
                continue
            stat = path.stat()
            files.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= self._settings.cover_pictures_cache_max_bytes:
                break
            if path != keep:
                path.unlink(missing_ok=True)
                total -= size

    def status(self) -> dict[str, Any]:
        sizes = [path.stat().st_size for path in self._root.glob("*.bundle")] if self._root.exists() else []
        return {
            "enabled": self.enabled,
            "recipe": RECIPE_VERSION,
            "files": len(sizes),
            "bytes": sum(sizes),
            "max_bytes": self._settings.cover_pictures_cache_max_bytes,
            "last_seconds": self.last_seconds,
            "recent_failures": len(self._failed),
        }
