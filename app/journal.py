"""What happened, on disk for seven days, so that a problem can be looked at afterwards.

Every press of the knob, every request to Spotify with its answer, every answer to the knob, each change of the
player and of the speakers, and each error. `about` is the id of the command that caused an entry, so one press can
be followed from the knob to Spotify and back. One JSON object per line, one file per hour, beside the state file.

It is only a help: a full disk or a damaged file never stops a command. Nothing here waits for the disk.
"""

import json
import logging
import re
import threading
import time
import traceback
from collections import deque
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)

WRITE_EVERY_SECONDS = 1.0
CLEAN_EVERY_SECONDS = 600.0
# More than this in one second is a loop that went wrong, not something to read.
MOST_WAITING = 5_000
MOST_TEXT = 4_000
FILE_NAME = "%Y-%m-%dT%H"
SECRET_NAME = re.compile(r"pass(word|wd|phrase)?$|psk|secret|token|api_?key|authorization|cookie|credential", re.IGNORECASE)
SECRET_TEXT = re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}|\b((?:access_|refresh_)?token|client_secret)=[^&\s\"']+|(?<=[?&])(code|state)=[^&\s\"']+")

# The command, or the HTTP request, that the running code works for.
about: ContextVar[str | None] = ContextVar("journal_about", default=None)


def without_secrets(value: Any) -> Any:
    """No entry should hold one. This is for the day when something new does."""
    if isinstance(value, dict):
        return {
            key: "***" if item not in (None, "", True, False) and SECRET_NAME.search(str(key)) else without_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [without_secrets(item) for item in value]
    if isinstance(value, str):
        text = SECRET_TEXT.sub(lambda found: f"{found[1] or found[2] or found[3]}=***", value)
        return text if len(text) <= MOST_TEXT else f"{text[:MOST_TEXT]}... [{len(text) - MOST_TEXT} more]"
    return value


def readable(text: str | None) -> Any:
    """The value of a JSON text, or the text."""
    if not text:
        return text or None
    try:
        return json.loads(text)
    except ValueError:
        return text


class Journal:
    def __init__(self) -> None:
        self._folder: Path | None = None
        self._days, self._most_bytes = 7.0, 0
        self._waiting: deque[str] = deque()
        self._lost = 0
        self._last: dict[str, Any] = {}
        self._lock = threading.Lock()  # For the files.
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._failed = False

    @property
    def running(self) -> bool:
        return self._thread is not None

    def start(self, folder: Path, *, days: float, most_bytes: int) -> None:
        if days <= 0 or self.running:
            return
        self._folder, self._days, self._most_bytes = folder, days, most_bytes
        self._last.clear()
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, name="journal", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is not None:
            self._wake.set()
            thread.join(timeout=5)
            self._write()

    def record(self, what: str, *, problem: bool = False, **fields: Any) -> None:
        """Never raises: whoever calls is in the middle of something more important."""
        if not self.running:
            return
        try:
            entry: dict[str, Any] = {"at": datetime.now(UTC).isoformat(timespec="milliseconds"), "what": what}
            if about.get():
                entry["about"] = about.get()
            if problem:
                entry["problem"] = True
            entry |= {key: without_secrets(value) for key, value in fields.items() if value is not None}
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str)
        except Exception as exc:
            line = json.dumps({"at": datetime.now(UTC).isoformat(), "what": what, "unreadable": type(exc).__name__})
        if len(self._waiting) >= MOST_WAITING:
            self._lost += 1
            return
        self._waiting.append(line)

    def changed(self, what: str, view: Any, *, problem: bool = False) -> None:
        """Only when it differs from the last time."""
        if self.running and (what not in self._last or self._last[what] != view):
            self._last[what] = view
            self.record(what, problem=problem, now=view)

    def failure(self, what: str, exc: BaseException, **fields: Any) -> None:
        where = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=-6))
        self.record(what, problem=True, error=str(exc), type=type(exc).__name__, where=where[-MOST_TEXT:], **fields)

    # Files

    def _run(self) -> None:
        cleaned_at = float("-inf")
        while self.running:
            if time.monotonic() - cleaned_at > CLEAN_EVERY_SECONDS:
                self._clean()
                cleaned_at = time.monotonic()
            self._wake.wait(WRITE_EVERY_SECONDS)
            self._write()

    def _write(self) -> None:
        lines: list[str] = []
        while self._waiting:
            lines.append(self._waiting.popleft())
        if self._lost:
            lines.append(json.dumps({"at": datetime.now(UTC).isoformat(), "what": "lost", "problem": True, "entries": self._lost}))
            self._lost = 0
        if not lines or self._folder is None:
            return
        try:
            with self._lock:
                self._folder.mkdir(parents=True, exist_ok=True)
                path = self._folder / f"{datetime.now(UTC).strftime(FILE_NAME)}.jsonl"
                is_new = not path.exists()
                with path.open("a", encoding="utf-8") as file:
                    if is_new:
                        path.chmod(0o600)
                    file.write("\n".join(lines) + "\n")
            self._failed = False
        except OSError as exc:
            if not self._failed:  # Once, not every second.
                logger.warning("The journal cannot be written: %s", type(exc).__name__)
            self._failed = True

    def files(self) -> list[tuple[datetime, Path]]:
        """From old to new, with the hour that each one covers."""
        found = []
        for path in self._folder.glob("*.jsonl") if self._folder is not None else ():
            try:
                found.append((datetime.strptime(path.stem, FILE_NAME).replace(tzinfo=UTC), path))
            except ValueError:
                continue  # Not one of ours.
        return sorted(found)

    def _clean(self) -> None:
        """Out goes what is too old, and the oldest when all of it takes too much room."""
        try:
            oldest = datetime.now(UTC) - timedelta(days=self._days, hours=1)
            room = self._most_bytes
            for hour, path in reversed(self.files()):
                size = path.stat().st_size
                room -= size
                if hour < oldest or room < 0:
                    path.unlink()
        except OSError as exc:
            logger.warning("Old parts of the journal cannot be removed: %s", type(exc).__name__)

    def read(
        self,
        since: datetime,
        until: datetime,
        *,
        problems: bool = False,
        about_id: str | None = None,
        what: Iterable[str] = (),
        contains: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """The newest `limit` entries of that time, from old to new."""
        self._write()
        wanted = set(what)
        found: deque[dict[str, Any]] = deque(maxlen=limit)
        first, last = since.astimezone(UTC).isoformat(timespec="milliseconds"), until.astimezone(UTC).isoformat(timespec="milliseconds")
        for hour, path in self.files():
            if hour > until or hour + timedelta(hours=1, seconds=10) < since:
                continue
            for line in self._lines(path):
                if contains and contains.casefold() not in line.casefold():
                    continue
                try:
                    entry = json.loads(line)
                    if not first <= entry["at"] <= last:
                        continue
                except (ValueError, KeyError, TypeError):
                    continue  # Cut off when the power went.
                if (problems and not entry.get("problem")) or (about_id and entry.get("about") != about_id):
                    continue
                if not wanted or entry.get("what") in wanted:
                    found.append(entry)
        return list(found)

    @staticmethod
    def _lines(path: Path) -> Iterator[str]:
        try:
            with path.open(encoding="utf-8", errors="replace") as file:
                yield from file
        except OSError:
            return

    def status(self) -> dict[str, Any]:
        try:
            files = self.files()
            size = sum(path.stat().st_size for _, path in files)
        except OSError:
            files, size = [], 0
        return {"on": self.running, "since": files[0][0].isoformat() if files else None, "bytes": size, "days": self._days}


def as_text(entry: dict[str, Any], zone: Any) -> str:
    """One line for people."""
    at = datetime.fromisoformat(entry["at"]).astimezone(zone).strftime("%d %b %H:%M:%S.%f")[:-3]
    rest = {key: value for key, value in entry.items() if key not in ("at", "what", "about", "problem")}
    if set(rest) == {"now"}:
        rest = rest["now"] if isinstance(rest["now"], dict) else rest
    words = " ".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in rest.items())
    return f"{at} {'!' if entry.get('problem') else ' '} {entry['what']:<12} {('[' + entry['about'] + '] ') if entry.get('about') else ''}{words}"


class WarningsToJournal(logging.Handler):
    """What the bridge and its server write about trouble goes in too."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == __name__:
            return  # Its own trouble must not come back to it.
        try:
            where = "".join(traceback.format_exception(*record.exc_info, limit=-6)) if record.exc_info and record.exc_info[0] else None
            journal.record("warning", problem=True, level=record.levelname, source=record.name, text=record.getMessage(), where=where)
        except Exception:
            self.handleError(record)


class HttpToJournal:
    """Every HTTP request that changes something or fails. Only the path: a query can hold a login code."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._count = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not journal.running:
            await self.app(scope, receive, send)
            return
        self._count += 1
        changes = scope["method"] not in ("GET", "HEAD", "OPTIONS")
        token = about.set(f"http-{self._count}") if changes else None
        started_at, status = time.monotonic(), 0

        async def seen(message: Any) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, seen)
        finally:
            if changes or status >= 400 or not status:
                journal.record(
                    "http", problem=status >= 400 or not status, method=scope["method"], path=scope["path"], status=status,
                    sender=(scope.get("client") or [None])[0], ms=round((time.monotonic() - started_at) * 1000),
                )
            if token is not None:
                about.reset(token)


journal = Journal()
