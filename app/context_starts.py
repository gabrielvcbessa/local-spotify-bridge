"""How a playlist or album begins, to know what comes after its last song when it repeats.

Spotify's queue ends with the list and does not say that it starts again. The bridge asks nothing for this. It uses
what passes by anyway: the first page of a song list that the knob opened, a playlist started from its top, and the
song that followed the last one. In the queue, songs that somebody added look like the others. So from what played,
only the first song counts until a second time shows the same songs after it.
"""

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .models import PlaybackSnapshot
from .play_history import ONLY_PREVIOUS, is_same_song, playback_context, track_preview_from_snapshot


LIMIT = 50
KEEP_SECONDS = 24 * 3600.0
UPCOMING_TRACKS = 3
# The next song and those after it.
SONGS = 1 + UPCOMING_TRACKS

Track = dict[str, Any]


@dataclass
class _Start:
    tracks: list[Track]
    sure: int
    # Spotify's mark for this state of the playlist, when it is known.
    version: str | None
    at: float


class ContextStarts:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._starts: OrderedDict[str, _Start] = OrderedDict()
        self.version_of: Callable[[str], str | None] = lambda _uri: None

    def read(self, uri: str, tracks: list[Track]) -> None:
        """The first songs as the list itself names them."""
        if tracks:
            self._keep(uri, tracks[:SONGS], len(tracks[:SONGS]))

    def played(self, state: PlaybackSnapshot) -> None:
        """The first song plays now, and this is the queue after it."""
        uri = playback_context(state)["uri"]
        first = track_preview_from_snapshot(state)
        if not uri or first is None:
            return
        tracks = [{key: value for key, value in first.items() if key not in ONLY_PREVIOUS}]
        if state.next_track:
            tracks += [state.next_track, *state.upcoming]
        tracks, sure, known = tracks[:SONGS], 1, self._valid(uri)
        if known is not None:
            same = 0
            for one, other in zip(known.tracks, tracks, strict=False):
                if not is_same_song(one, other):
                    break
                same += 1
            if same and known.sure >= same:
                return  # Nothing new, or a song in between that somebody added.
            sure = max(1, same)
        self._keep(uri, tracks, sure)

    def songs(self, uri: str) -> list[Track]:
        known = self._valid(uri)
        return known.tracks[: known.sure] if known is not None else []

    def _keep(self, uri: str, tracks: list[Track], sure: int) -> None:
        self._starts[uri] = _Start(tracks, sure, self.version_of(uri), self._clock())
        self._starts.move_to_end(uri)
        while len(self._starts) > LIMIT:
            self._starts.popitem(last=False)

    def remember(self, now: float) -> dict[str, Any]:
        age = self._clock()
        return {
            uri: {"tracks": start.tracks, "sure": start.sure, "version": start.version, "at": int(now - (age - start.at))}
            for uri, start in self._starts.items()
        }

    def restore(self, entries: dict[str, Any], now: float) -> None:
        for uri, entry in list(entries.items())[-LIMIT:]:
            tracks, sure, version = entry["tracks"], entry["sure"], entry.get("version")
            whole = isinstance(tracks, list) and all(isinstance(track, dict) and track.get("id") for track in tracks)
            if not whole or not isinstance(sure, int) or not 1 <= sure <= len(tracks) <= SONGS:
                continue
            if uri not in self._starts and 0 <= now - entry["at"] < KEEP_SECONDS:
                self._starts[uri] = _Start(tracks, sure, version, self._clock() - (now - entry["at"]))

    def _valid(self, uri: str) -> _Start | None:
        known = self._starts.get(uri)
        if known is None:
            return None
        changed = known.version is not None and self.version_of(uri) not in (None, known.version)
        if changed or self._clock() - known.at > KEEP_SECONDS:
            del self._starts[uri]
            return None
        return known


def starts_again(state: PlaybackSnapshot | None) -> bool:
    """After the queue of this state, the list begins again in the same order."""
    return bool(
        state is not None
        and state.queue_left is not None
        and state.repeat_state == "context"
        and state.shuffle_state is False
        and playback_context(state)["uri"]
    )


def with_start(state: PlaybackSnapshot, starts: list[Track]) -> PlaybackSnapshot:
    """The state with the first songs of the list behind the end of its queue."""
    known = [track_preview_from_snapshot(state) or {}]
    line = [state.next_track, *state.upcoming] if state.next_track else []
    for track in starts:
        if len(line) >= SONGS or any(is_same_song(track, other) for other in known + line):
            break
        line.append(track)
    if not line:
        return state
    return state.model_copy(update={"next_track": line[0], "upcoming": line[1:]})
