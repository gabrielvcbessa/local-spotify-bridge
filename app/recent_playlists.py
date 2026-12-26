"""The playlists that really played, and where, as a small file that outlives a restart."""

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .clock import local_time
from .config import Settings
from .models import PlaybackSnapshot
from .play_history import playback_context


logger = logging.getLogger(__name__)

LIMIT = 20
# While one playlist plays on, its time in the file may be this old.
SAVE_AGAIN_SECONDS = 600.0


class RecentPlaylists:
    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.time) -> None:
        self._path = Path(settings.data_path).with_name("recent-playlists.json")
        self._zone = settings.time_zone
        self._clock = clock
        self._saved_at = 0.0
        # Uri and time of the last playback, newest first.
        self.played: list[dict[str, Any]] = []
        self.room: dict[str, str | None] | None = None
        # The playlist that plays or is paused.
        self.current: str | None = None
        self._song: str | None = None
        # The playlists at the top of the list as it was sent.
        self.top: list[str] = []
        self._load()

    @property
    def last(self) -> str | None:
        return self.played[0]["uri"] if self.played else None

    def observe(self, state: PlaybackSnapshot | None) -> bool:
        """Take over what plays. True when it is another playlist or another room than before."""
        uri = playing_playlist(state)
        song = state.item_uri if state is not None else None
        if uri is not None or song is None or song != self._song or playback_context(state)["uri"] is not None:
            # Spotify leaves the context out now and then. The same song is then still in its playlist.
            self.current = uri
        self._song = song
        if state is None or uri is None or not state.is_playing:
            return False
        room = {"id": state.device_id, "name": state.device_name}
        if not any(room.values()):
            room = self.room
        changed = uri != self.last or room != self.room
        self.played = [{"uri": uri, "at": self._clock()}, *(entry for entry in self.played if entry["uri"] != uri)][:LIMIT]
        self.room = room
        if changed or self._clock() - self._saved_at >= SAVE_AGAIN_SECONDS:
            self._save()
        return changed

    def before(self, known: list[str]) -> dict[str, str]:
        """The two that played last apart from the current one, with the word for the time."""
        entries = [entry for entry in self.played if entry["uri"] != self.current and entry["uri"] in known][:2]
        today = self._day(self._clock())
        marks = {}
        for place, entry in enumerate(entries):
            day = self._day(entry["at"])
            if day >= today:
                marks[entry["uri"]] = "today" if place else "before"
            else:
                marks[entry["uri"]] = "yesterday" if day == today - timedelta(days=1) else "earlier"
        return marks

    def set_top(self, top: list[str]) -> None:
        if top != self.top:
            self.top = top
            self._save()

    def _day(self, seconds: float):
        return local_time(self._zone, datetime.fromtimestamp(seconds, UTC)).date()

    def _load(self) -> None:
        try:
            content = json.loads(self._path.read_text(encoding="utf-8"))
            played = [{"uri": str(entry["uri"]), "at": float(entry["at"])} for entry in content["played"]]
            for entry in played:
                self._day(entry["at"])
            room = content.get("room")
            room = {"id": room.get("id"), "name": room.get("name")} if room else None
            if room and not all(value is None or isinstance(value, str) for value in room.values()):
                raise TypeError
            self.played, self.room, self.top = played[:LIMIT], room, [str(uri) for uri in content.get("top") or []]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            logger.warning("The recent playlists could not be read: %s", type(exc).__name__)

    def _save(self) -> None:
        self._saved_at = self._clock()
        temporary = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            content = {"played": self.played, "room": self.room, "top": self.top}
            temporary.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self._path)
        except OSError as exc:
            # Nice to have. The music goes on without it.
            logger.warning("The recent playlists could not be saved: %s", type(exc).__name__)


def playing_playlist(state: PlaybackSnapshot | None) -> str | None:
    """The playlist of the state, playing or paused."""
    if state is None:
        return None
    context = playback_context(state)
    return context["uri"] if context["type"] == "playlist" else None
