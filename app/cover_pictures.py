"""The pictures of a song for the knob: made ahead, kept on disk, handed out by image id.

One file per cover and recipe holds all its pictures. The work happens in app/cover_worker.py, one cover
at a time, in the process of app/cover_process.py.
"""

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .cover_process import CoverProcess, PicturesUnavailable
from .cover_worker import RECIPE_VERSION, BadBundle, Picture, read_bundle
from .image_fetch import ImageNotAllowed, ImageUnavailable
from .models import PlaybackSnapshot


logger = logging.getLogger(__name__)

IMAGE_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
SONGS_IN_MEMORY = 8
RETRY_AFTER_SECONDS = 60.0
RETRY_MAX_SECONDS = 900.0
MAX_WAITING = 8
KNOWN_URLS = 200
# A file that is still unfinished after this time was left by a bridge that was stopped.
TEMPORARY_SECONDS = 600.0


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

    def picture(self, name: str) -> Picture:
        return next(entry for entry in self.header["pictures"] if entry["name"] == name), self.files[name]

    def version(self, name: str) -> str:
        return self.picture(name)[0]["version"]


@dataclass
class Parts:
    """What is known of a cover while it is drawn."""

    kind: str | None = None
    pictures: dict[str, Picture] = field(default_factory=dict)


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


def upcoming_covers(state: PlaybackSnapshot | None) -> list[tuple[str, str] | None]:
    """The same for the songs after the next one, in order."""
    return [_cover(track.get("album_art_id"), track.get("album_art_url")) for track in state.upcoming] if state else []


def _cover(image_id: Any, url: Any) -> tuple[str, str] | None:
    if not isinstance(image_id, str) or not isinstance(url, str) or not IMAGE_ID.fullmatch(image_id):
        return None
    return image_id, url


class CoverPictures:
    def __init__(
        self,
        settings: Settings,
        fetch: Callable[[str], Awaitable[bytes]],
        *,
        worker: CoverProcess | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._fetch = fetch
        self._worker = worker or CoverProcess()
        self._clock = clock
        self._root = Path(settings.data_path).parent / "cover-pictures"
        self._memory: OrderedDict[str, SongPictures] = OrderedDict()
        self._urls: OrderedDict[str, str] = OrderedDict()
        self._failed: dict[str, tuple[float, PicturesUnavailable]] = {}
        self._tasks: dict[str, asyncio.Task[SongPictures]] = {}
        # The covers of the current, next, previous and upcoming songs, most urgent first.
        self._shown: list[str] = []
        # Started only because they were shown. They are dropped when they no longer are.
        self._ahead_only: set[str] = set()
        self._retries: dict[str, asyncio.TimerHandle] = {}
        self._failures_in_a_row: dict[str, int] = {}
        # One cover is made at a time: who looks on the disk, who waits, and who works.
        self._looking: set[str] = set()
        self._waiting: dict[str, asyncio.Future[None]] = {}
        self._working: str | None = None
        # The download and drawing of `_working`. It is given up when the current song needs the turn.
        self._work: asyncio.Task[tuple[SongPictures, bytes]] | None = None
        self._current: str | None = None
        # The pictures of covers in work that are done already, and a future that ends with the next one.
        self._parts: dict[str, Parts] = {}
        self._next_part: dict[str, asyncio.Future[None]] = {}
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
        if image_id in self._memory or self._is_stored(image_id):
            return "ready"
        return "failed" if self._recent_failure(image_id) else "preparing"

    def prepare(self, state: PlaybackSnapshot | None) -> None:
        """Make the pictures for this song, its neighbours and those after them, without waiting for them."""
        if not self.enabled:
            return
        covers = [
            cover for cover in (*state_covers(state).values(), *upcoming_covers(state)) if cover is not None
        ]
        for image_id, url in covers:
            self._remember_url(image_id, url)
        self._shown = list(dict.fromkeys(image_id for image_id, _ in covers))
        self._current = state.album_art_id if state is not None else None
        # A newer state replaces what an older one still waits for. The cover in work is finished, unless the
        # current song needs the turn.
        for image_id in self._ahead_only - set(self._shown) - {self._working}:
            self._forget(image_id)
        for image_id in set(self._retries) - set(self._shown):
            self._retries.pop(image_id).cancel()
            self._failures_in_a_row.pop(image_id, None)
        for image_id in self._shown:
            self._make_ahead(image_id)

    def _forget(self, image_id: str) -> None:
        """At once, so the same cover can be started again before this task has ended."""
        self._tasks.pop(image_id).cancel()
        self._looking.discard(image_id)
        self._ahead_only.discard(image_id)
        self._parts.pop(image_id, None)

    def _make_ahead(self, image_id: str) -> None:
        if image_id in self._memory or image_id in self._tasks:
            return
        if self._recent_failure(image_id) is not None:
            self._retry_later(image_id)
            return
        self._start(image_id)
        self._ahead_only.add(image_id)

    def _retry_later(self, image_id: str) -> None:
        """One failed download must not cost the light for the rest of a song."""
        if image_id not in self._shown or image_id in self._retries:
            return
        delay = min(RETRY_AFTER_SECONDS * 2 ** self._failures_in_a_row.get(image_id, 0), RETRY_MAX_SECONDS)
        self._retries[image_id] = asyncio.get_running_loop().call_later(delay, self._retry, image_id)

    def _retry(self, image_id: str) -> None:
        self._retries.pop(image_id, None)
        self._failures_in_a_row[image_id] = min(self._failures_in_a_row.get(image_id, 0) + 1, 10)
        self._failed.pop(image_id, None)
        self._make_ahead(image_id)

    async def get(self, image_id: str) -> SongPictures:
        found = self._find_or_start(image_id)
        # The work goes on for the next caller when this one gives up.
        return found if isinstance(found, SongPictures) else await asyncio.shield(found)

    def _find_or_start(self, image_id: str) -> SongPictures | asyncio.Task[SongPictures]:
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
            others = len(self._tasks.keys() - set(self._shown))
            if others >= MAX_WAITING and image_id not in self._shown:
                raise PicturesUnavailable("Too many covers are waiting.", status_code=503)
            task = self._start(image_id)
        self._ahead_only.discard(image_id)
        return task

    async def picture(self, image_id: str, name: str) -> tuple[Picture, str | None]:
        """One picture as soon as it is done, and the kind of the cover, or None when that is not known yet."""
        found = self._find_or_start(image_id)
        if isinstance(found, SongPictures):
            return found.picture(name), found.header["kind"]
        while not found.done():
            parts = self._parts.get(image_id)
            if parts is not None and name in parts.pictures:
                return parts.pictures[name], parts.kind
            news = self._next_part.get(image_id)
            if news is None:  # _finished removes it.
                news = self._next_part[image_id] = asyncio.get_running_loop().create_future()
            await asyncio.wait({found, news}, return_when=asyncio.FIRST_COMPLETED)
        song = found.result()
        return song.picture(name), song.header["kind"]

    def _show_part(self, image_id: str, entry: dict[str, Any], payload: bytes, kind: str | None) -> None:
        parts = self._parts.setdefault(image_id, Parts())
        parts.pictures[entry["name"]] = (entry, payload)
        parts.kind = kind or parts.kind
        news = self._next_part.pop(image_id, None)
        if news is not None:
            news.set_result(None)

    def _start(self, image_id: str) -> asyncio.Task[SongPictures]:
        # From the start, so a less urgent cover cannot overtake before this one has looked.
        self._looking.add(image_id)
        task = asyncio.create_task(self._load_or_make(image_id))
        self._tasks[image_id] = task
        task.add_done_callback(lambda done: self._finished(image_id, done))
        return task

    def _finished(self, image_id: str, task: asyncio.Task[SongPictures]) -> None:
        if self._tasks.get(image_id) is task:
            del self._tasks[image_id]
            self._ahead_only.discard(image_id)
            self._looking.discard(image_id)
            self._parts.pop(image_id, None)
            self._next_part.pop(image_id, None)
        self._give_turn()
        if not task.cancelled():
            task.exception()  # Also when nobody waits any more.

    async def _load_or_make(self, image_id: str) -> SongPictures:
        try:
            song = await asyncio.to_thread(self._read, image_id)
            if song is None:
                song = await self._make_in_turn(image_id)
        except Exception as exc:
            failure = exc
            if not isinstance(failure, PicturesUnavailable):
                logger.exception("Could not make the pictures of a cover")
                failure = PicturesUnavailable("The pictures cannot be made now.", status_code=503)
            self._failed[image_id] = (self._clock(), failure)
            self._retry_later(image_id)
            await self._tell(image_id)
            raise failure from exc.__cause__
        self._failed.pop(image_id, None)
        self._failures_in_a_row.pop(image_id, None)
        retry = self._retries.pop(image_id, None)
        if retry is not None:
            retry.cancel()
        self._memory[image_id] = song
        while len(self._memory) > SONGS_IN_MEMORY:
            self._memory.popitem(last=False)
        await self._tell(image_id)
        return song

    async def _make_in_turn(self, image_id: str) -> SongPictures:
        while (made := await self._make_at_turn(image_id)) is None:
            pass  # It made room for the current song, and waits again.
        song, data = made
        try:
            await asyncio.to_thread(self._write, image_id, data)
        except OSError as exc:
            logger.warning("Could not store the pictures of a cover: %s", exc)
        return song

    async def _make_at_turn(self, image_id: str) -> tuple[SongPictures, bytes] | None:
        turn = self._waiting[image_id] = asyncio.get_running_loop().create_future()
        self._looking.discard(image_id)
        self._give_turn()
        try:
            await turn
            work = self._work = asyncio.create_task(self._make(image_id))
            self._give_turn()  # The current song may have come since.
            # Cancelled is either this task, which wait() raises, or only the work.
            try:
                await asyncio.wait({work})
            finally:
                self._work = None
                work.cancel()
            return None if work.cancelled() else work.result()
        finally:
            if self._waiting.get(image_id) is turn:
                del self._waiting[image_id]
            if turn.done() and not turn.cancelled() and self._working == image_id:
                self._working = None
            self._give_turn()

    def _urgency(self, image_id: str) -> int:
        return self._shown.index(image_id) if image_id in self._shown else len(self._shown)

    def _give_turn(self) -> None:
        """The songs of the knob go first, in their order, then the others in the order they came.

        The current song does not even wait for the cover in work, which is then made again later.
        """
        if self._working is not None:
            if self._current in self._waiting and self._working != self._current and self._work is not None:
                if self._working in self._ahead_only - set(self._shown):
                    self._forget(self._working)
                else:
                    self._work.cancel()
            return
        # A cancelled song stays here until its own task runs again. It must not get the turn.
        self._waiting = {image_id: turn for image_id, turn in self._waiting.items() if not turn.done()}
        if not self._waiting:
            return
        first = min(self._waiting, key=self._urgency)
        if any(self._urgency(image_id) < self._urgency(first) for image_id in self._looking):
            return  # It is on its way, and will ask again.
        self._working = first
        self._waiting.pop(first).set_result(None)

    async def _make(self, image_id: str) -> tuple[SongPictures, bytes]:
        self._worker.warm()  # It can start while the cover is on its way.
        url = self._urls.get(image_id) or f"https://i.scdn.co/image/{image_id}"
        try:
            raw = await self._fetch(url)
        except (ImageNotAllowed, ImageUnavailable) as exc:
            missing = getattr(exc, "status_code", None) == 404
            raise PicturesUnavailable(str(exc), status_code=404 if missing else 502) from exc
        started = self._clock()
        data = await self._worker.draw(
            raw,
            self._settings.cover_pictures_timeout_seconds,
            lambda *part: self._show_part(image_id, *part),
        )
        self.last_seconds = round(self._clock() - started, 2)
        try:
            return SongPictures(image_id, *read_bundle(data)), data
        except BadBundle as exc:
            raise PicturesUnavailable("The pictures could not be made from this cover.") from exc

    async def _tell(self, image_id: str) -> None:
        if self._ready_handler is None:
            return
        try:
            await self._ready_handler(image_id)
        except Exception:
            logger.exception("Could not announce the pictures of a cover")

    async def stop(self) -> None:
        self._shown = []
        for retry in self._retries.values():
            retry.cancel()
        self._retries.clear()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._worker.stop()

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

    def _is_stored(self, image_id: str) -> bool:
        try:
            return self._path(image_id).exists()
        except OSError:
            return False

    def _read(self, image_id: str) -> SongPictures | None:
        path = self._path(image_id)
        try:
            song = SongPictures(image_id, *read_bundle(path.read_bytes()))
            with suppress(OSError):
                path.touch()  # The least recently used go first.
            return song
        except FileNotFoundError:
            return None
        except BadBundle:
            with suppress(OSError):
                path.unlink()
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
            with suppress(FileNotFoundError):
                stat = path.stat()
                if path.suffix == ".tmp" and time.time() - stat.st_mtime < TEMPORARY_SECONDS:
                    continue  # Another cover is being stored right now.
                if not path.name.endswith(f".{RECIPE_VERSION}.bundle"):
                    path.unlink(missing_ok=True)
                    continue
                files.append((stat.st_mtime, stat.st_size, path))
        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= self._settings.cover_pictures_cache_max_bytes:
                break
            if path != keep:
                path.unlink(missing_ok=True)
                total -= size

    def status(self) -> dict[str, Any]:
        sizes = []
        with suppress(OSError):  # No folder yet, or no access to it.
            for path in self._root.iterdir():
                with suppress(FileNotFoundError):  # A thread may be pruning.
                    sizes.append(path.stat().st_size)
        return {
            "enabled": self.enabled,
            "recipe": RECIPE_VERSION,
            "files": len(sizes),
            "bytes": sum(sizes),
            "max_bytes": self._settings.cover_pictures_cache_max_bytes,
            "last_seconds": self.last_seconds,
            "worker": {
                "running": self._worker.running,
                "starts": self._worker.starts,
                "peak_mb": self._worker.peak_megabytes,
            },
            "recent_failures": len(self._failed),
        }
