"""What played before the current song, so that the knob can show the previous one before it starts.

Spotify tells the next songs but not the previous ones. The bridge therefore remembers the songs it saw, for as
long as the music comes from the same playlist or album. It is a good guess and no promise: Spotify may know
better, for example after a song was picked by hand. The first step back then shows it, and the guesses go.
"""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from .editions import same_recording, similar_name
from .models import PlaybackSnapshot


HISTORY_LIMIT = 20
TRACK_END_MS = 8_000
# A longer pause between two songs is taken for the end of a session.
SESSION_GAP_SECONDS = 3600.0

Track = dict[str, Any]


class PlayHistory:
    def __init__(self) -> None:
        self._past: list[Track] = []
        # Songs that were left by going back. The last one comes next.
        self._ahead: list[Track] = []
        self._current: PlaybackSnapshot | None = None
        # The next song and those after it, as Spotify told them for the current one.
        self._line: list[Track] = []
        # Changes when what lies below the known songs is no longer what played before them.
        self._session = 0
        self._first: Track | None = None

    @property
    def _next(self) -> Track | None:
        return self._line[0] if self._line else None

    @property
    def previous(self) -> Track | None:
        """Never the current song, also when it was played twice."""
        return next((track for track in reversed(self._past) if not _is_current(track, self._current)), None)

    @property
    def following(self) -> Track | None:
        """The song that was just left by going back, in the form of `next_track`."""
        if not self._ahead or _is_current(self._ahead[-1], self._current):
            return None
        return {key: value for key, value in self._ahead[-1].items() if key not in ONLY_PREVIOUS}

    def observe(
        self, state: PlaybackSnapshot, *, forward: bool = False, back: bool = False, steps: Sequence[str] = ()
    ) -> None:
        """Take over a new state. `forward` and `back` say that such a command is still open.

        `steps` are all "next" and "previous" since the last state, when they are known for certain.
        """
        if not (state.item_id or state.item_uri):
            return  # Between two songs, or an advertisement.
        old = self._current
        if old is None:
            self._restart(state)
            return
        if not self._another_song(old, state):
            if playback_context(state)["uri"] is None and playback_context(old)["uri"] is not None:
                return  # Spotify leaves the context out now and then.
            if playback_context(state)["uri"] != playback_context(old)["uri"]:
                self._restart(state)
                return
            if state.shuffle_state != old.shuffle_state:
                self._ahead = []
            self._current, self._line = state, _line(state) or self._line
            return

        if steps:
            self._follow(steps, old, state)
            self._current, self._line = state, _line(state)
            return

        is_next = any(track is not None and is_track(track, state) for track in (self._next, self._last_left()))
        depth = self._depth(state)
        skipped = self._skipped(old, state) if (depth is None or forward) and not is_next and not back else []
        expected = is_next or bool(skipped)
        if not same_playback_scope(old, state) and not _same_queue_without_context(old, state, expected, depth):
            self._restart(state)
            return
        if self._went_back(old, is_next, depth, forward=forward, back=back):
            self._step_back(depth)
        elif back and not is_next:
            # Spotify went back to a song that never played here, so its order is another one.
            self._past, self._ahead = [], [track_preview_from_snapshot(old)]
            self._session += 1
        else:
            self._step_forward(state, skipped)
        self._current, self._line = state, _line(state)

    def _follow(self, steps: Sequence[str], old: PlaybackSnapshot, state: PlaybackSnapshot) -> None:
        """Go to the song that the steps lead to, over the songs between."""
        ahead = self._line or self._ahead[::-1]
        place, seen = self._place(steps, ahead, state)
        if place is None or not (same_playback_scope(old, state) or _same_queue_without_context(old, state, seen, None)):
            self._restart(state)
            if set(steps) == {"previous"} and same_playback_scope(old, state):
                self._ahead = [track_preview_from_snapshot(old)]
        elif place > 0:
            self._step_forward(state, _played_in(old, ahead[: place - 1]))
        else:
            self._step_back(-place - 1)

    def _place(self, steps: Sequence[str], ahead: list[Track], state: PlaybackSnapshot) -> tuple[int | None, bool]:
        """How many songs further the state is, negative for back, and whether its song was found there.

        The count alone is not certain: "previous" can start the same song again, and Spotify can lose a step.
        """
        wanted = sum(1 if step == "next" else -1 for step in steps)
        songs: dict[int, Track] = {}
        if "next" in steps:
            songs |= dict(enumerate(ahead, 1))
        if "previous" in steps:
            songs |= {-place: track for place, track in enumerate(reversed(self._past), 1)}
        found = [place for place, track in songs.items() if is_track(track, state)]
        if found:
            return min(found, key=lambda place: abs(place - wanted)), True
        if "previous" not in steps:
            # An edition with another name, or an unknown song. Without the song before it, better none than a wrong one.
            return (wanted if wanted - 1 <= len(ahead) else None), False
        for place in (wanted, wanted + 1):
            if place in songs and similar_name(songs[place], track_preview_from_snapshot(state) or {}):
                return place, True
        return None, False

    def _another_song(self, old: PlaybackSnapshot, state: PlaybackSnapshot) -> bool:
        """Another edition of the same song is no other song, unless it stands in the list after it."""
        if not playback_track_changed(old, state):
            return False
        listed = self._next is not None and _is_same_id(self._next, state)
        return listed or not _is_current(track_preview_from_snapshot(old) or {}, state)

    def _skipped(self, old: PlaybackSnapshot, state: PlaybackSnapshot) -> list[Track]:
        """The songs that several quick steps passed before the bridge saw them. They are the way back."""
        for place, track in enumerate(self._line):
            if is_track(track, state):
                return _played_in(old, self._line[:place])
        return []

    def _depth(self, state: PlaybackSnapshot) -> int | None:
        for matches in (_is_same_id, is_track):
            for depth, track in enumerate(reversed(self._past)):
                if matches(track, state):
                    return depth
        return None

    def _went_back(
        self, old: PlaybackSnapshot, is_next: bool, depth: int | None, *, forward: bool, back: bool
    ) -> bool:
        if depth is None:
            return False
        if back:
            return depth == 0 or not is_next
        if is_next or forward:
            return False
        # Without a known next song, the end of the old one tells the direction.
        return self._next is not None or not playback_ended(old, threshold_ms=TRACK_END_MS)

    def _step_back(self, depth: int) -> None:
        self._ahead.append(track_preview_from_snapshot(self._current))
        for _ in range(depth):
            self._ahead.append(self._past.pop())
        self._past.pop()
        del self._ahead[:-HISTORY_LIMIT]

    def _step_forward(self, state: PlaybackSnapshot, skipped: list[Track]) -> None:
        self._past += [track_preview_from_snapshot(self._current), *skipped]
        del self._past[:-HISTORY_LIMIT]
        steps = len(skipped) + 1
        if len(self._ahead) >= steps and is_track(self._ahead[-steps], state):
            del self._ahead[-steps:]
        else:
            self._ahead = []

    def _last_left(self) -> Track | None:
        return self._ahead[-1] if self._ahead else None

    def _restart(self, state: PlaybackSnapshot) -> None:
        self._past, self._ahead = [], []
        self._current, self._line = state, _line(state)
        self._first = track_preview_from_snapshot(state)
        self._session += 1

    def wants_older(self) -> Callable[[list[Track]], bool] | None:
        """For the time after a start: a function that takes songs from before, oldest first."""
        if self._past or self._current is None or not playback_context(self._current)["uri"]:
            return None
        session, first = self._session, self._first

        def add(tracks: list[Track]) -> bool:
            if session != self._session:
                return False
            while tracks and first is not None and is_same_song(tracks[-1], first):
                tracks = tracks[:-1]
            self._past = [*tracks, *self._past][-HISTORY_LIMIT:]
            return bool(tracks)

        return add


# `previous_track` has these fields and `next_track` does not.
ONLY_PREVIOUS = ("context_type", "context_uri", "album_uri")


def older_tracks(payload: Any, state: PlaybackSnapshot, preview: Callable[[Any], Track | None]) -> list[Track]:
    """The songs of the present session in Spotify's list of recently played songs, oldest first."""
    context = playback_context(state)
    later = datetime.now(UTC)
    tracks: list[Track] = []
    items = payload.get("items") if isinstance(payload, dict) else None
    for item in items or []:
        if not isinstance(item, dict):
            break
        played_in = item.get("context")
        if not isinstance(played_in, dict) or not context["uri"] or played_in.get("uri") != context["uri"]:
            break
        try:
            played_at = datetime.fromisoformat(str(item.get("played_at")).replace("Z", "+00:00"))
            if (later - played_at).total_seconds() > SESSION_GAP_SECONDS:
                break
        except (TypeError, ValueError):
            break
        later = played_at
        track = preview(item.get("track"))
        if track is None:
            break
        album = item["track"].get("album") or {}
        track |= {"context_type": context["type"], "context_uri": context["uri"], "album_uri": album.get("uri")}
        if not tracks or not is_same_song(tracks[-1], track):
            tracks.append(track)
    return tracks[::-1]


def is_first(state: PlaybackSnapshot) -> bool:
    """Spotify says that it cannot go back from here. An advertisement forbids that too, which says nothing."""
    actions = state.raw.get("actions")
    forbidden = actions.get("disallows") if isinstance(actions, dict) else None
    return isinstance(forbidden, dict) and forbidden.get("skipping_prev") is True and state.raw.get("currently_playing_type") != "ad"


def _line(state: PlaybackSnapshot) -> list[Track]:
    return [state.next_track, *state.upcoming] if state.next_track else []


def _played_in(state: PlaybackSnapshot, tracks: list[Track]) -> list[Track]:
    """Songs of the queue, as if they had played where this one plays."""
    context = playback_context(state)
    return [track | {"context_type": context["type"], "context_uri": context["uri"], "album_uri": None} for track in tracks]


def is_track(track: Track, state: PlaybackSnapshot) -> bool:
    """Whether this song plays, in this edition or in another one."""
    playing = {"uri": state.item_uri, "title": state.title, "artists": state.artists, "duration_ms": state.duration_ms}
    return _is_same_id(track, state) or same_recording(track, playing)


def is_same_song(one: Track, other: Track) -> bool:
    return bool(one.get("uri") and one["uri"] == other.get("uri")) or same_recording(one, other)


def _is_same_id(track: Track, state: PlaybackSnapshot) -> bool:
    if track.get("id") and state.item_id:
        return track["id"] == state.item_id
    return bool(track.get("uri") and track["uri"] == state.item_uri)


def _is_current(track: Track, state: PlaybackSnapshot | None) -> bool:
    return state is not None and is_track(track, state)


def _same_queue_without_context(
    old: PlaybackSnapshot, state: PlaybackSnapshot, is_next: bool, depth: int | None
) -> bool:
    """A list of single songs has no context, and each song has another album."""
    without = playback_context(old)["uri"] is None and playback_context(state)["uri"] is None
    return without and (is_next or depth is not None)


def playback_track_changed(previous: PlaybackSnapshot | None, current: PlaybackSnapshot | None) -> bool:
    if previous is None or current is None:
        return False
    previous_identity = previous.item_id or previous.item_uri
    current_identity = current.item_id or current.item_uri
    return bool(previous_identity and current_identity and previous_identity != current_identity)


def track_preview_from_snapshot(state: PlaybackSnapshot) -> dict[str, Any] | None:
    if not state.item_id and not state.item_uri:
        return None  # Its title says only what kind of thing plays, see `words_without_item`.
    context = playback_context(state)
    return {
        "id": state.item_id,
        "uri": state.item_uri,
        "title": state.title,
        "artists": state.artists,
        "artist_text": ", ".join(state.artists),
        "album": state.album,
        "album_art_url": state.album_art_url,
        "album_art_id": state.album_art_id,
        "duration_ms": state.duration_ms,
        "context_type": context["type"],
        "context_uri": context["uri"],
        "album_uri": playback_album_uri(state),
    }


def playback_ended(state: PlaybackSnapshot, *, threshold_ms: int) -> bool:
    if state.progress_ms is None or state.duration_ms is None:
        return False
    return max(state.duration_ms - state.progress_ms, 0) <= threshold_ms


def same_playback_scope(previous: PlaybackSnapshot, current: PlaybackSnapshot) -> bool:
    previous_context_uri = playback_context(previous)["uri"]
    current_context_uri = playback_context(current)["uri"]
    if previous_context_uri or current_context_uri:
        return bool(previous_context_uri and current_context_uri and previous_context_uri == current_context_uri)

    previous_album_uri = playback_album_uri(previous)
    current_album_uri = playback_album_uri(current)
    if previous_album_uri or current_album_uri:
        return bool(previous_album_uri and current_album_uri and previous_album_uri == current_album_uri)

    if previous.album_art_id or current.album_art_id:
        return bool(previous.album_art_id and current.album_art_id and previous.album_art_id == current.album_art_id)

    return bool(previous.album and current.album and previous.album == current.album and previous.artists == current.artists)


def playback_context(state: PlaybackSnapshot) -> dict[str, str | None]:
    raw_context = state.raw.get("context") if isinstance(state.raw, dict) else None
    if not isinstance(raw_context, dict):
        return {"type": None, "uri": None}
    context_type = raw_context.get("type")
    context_uri = raw_context.get("uri")
    return {
        "type": context_type if isinstance(context_type, str) else None,
        "uri": context_uri if isinstance(context_uri, str) else None,
    }


def playback_album_uri(state: PlaybackSnapshot) -> str | None:
    item = state.raw.get("item") if isinstance(state.raw, dict) else None
    if not isinstance(item, dict):
        return None
    album = item.get("album")
    if not isinstance(album, dict):
        return None
    uri = album.get("uri")
    return uri if isinstance(uri, str) else None
