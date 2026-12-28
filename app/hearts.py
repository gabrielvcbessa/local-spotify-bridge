"""Which songs are liked: the one that plays, and those before and after it, so that a skip shows the heart at once.

One request to Spotify covers all of them. A like or unlike of the knob counts more than an answer, because
Spotify's list of liked songs may be a little behind.

One recording can have several ids (see `app/editions.py`). It is liked when any of them is.
"""

import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import Any

from .editions import is_episode, linked_from
from .models import PlaybackSnapshot


LIMIT = 500
# How many ids Spotify takes in one request.
MOST_IDS = 50
# Longer than the last check of a like in `app/command_flow.py`.
HOLD_SECONDS = 20.0
# An answer about a song that was not near the playing one for this long is no answer any more.
KEEP_SECONDS = 600.0
# A song about which Spotify said nothing.
ASK_AGAIN_SECONDS = 30.0


class Hearts:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # By id: the answer of Spotify and its time.
        self._known: OrderedDict[str, tuple[bool, float]] = OrderedDict()
        # By id: what the knob asked for, and until when only that counts.
        self._held: dict[str, tuple[bool, float]] = {}
        # By id: when Spotify was last asked, with or without an answer.
        self._asked: dict[str, float] = {}
        self.other_ids: Callable[[str], Iterable[str]] = lambda _track_id: ()
        self.around: Callable[[], PlaybackSnapshot | None] = lambda: None

    def ids(self, track_id: str) -> list[str]:
        """This id first, and then the others of the same recording."""
        return list(dict.fromkeys([track_id, *self.other_ids(track_id)]))

    def hold(self, track_id: str, saved: bool) -> None:
        now = self._clock()
        self._held = {song: held for song, held in self._held.items() if now < held[1]}
        for song in self.ids(track_id):
            self._held[song] = (saved, now + HOLD_SECONDS)
        self._set(track_id, saved)

    def is_held(self, track_id: str, saved: bool) -> bool:
        held = self._held.get(track_id)
        return held is not None and self._clock() < held[1] and held[0] is saved

    def let_go(self, track_id: str, saved: bool) -> None:
        """Spotify never said the same. From now on its word counts."""
        for song in self.ids(track_id):
            self._held.pop(song, None)
        self._set(track_id, saved)

    def _set(self, track_id: str, saved: bool) -> None:
        """A like belongs to one id. An unlike takes all of them out of the list."""
        for song in [track_id] if saved else self.ids(track_id):
            self._keep(song, saved, self._clock())

    def held(self, track_id: str | None) -> bool | None:
        if not track_id:
            return None
        found = [held for song in self.ids(track_id) if (held := self._held.get(song)) and self._clock() < held[1]]
        return max(found, key=lambda held: held[1])[0] if found else None

    def of(self, track_id: str | None) -> bool | None:
        """None when nobody knows."""
        if not track_id:
            return None
        held = self.held(track_id)
        if held is not None:
            return held
        answers = [self._answer(song) for song in self.ids(track_id)]
        return True if True in answers else answers[0]

    def _answer(self, track_id: str) -> bool | None:
        known = self._known.get(track_id)
        return known[0] if known is not None and self._clock() - known[1] < KEEP_SECONDS else None

    def learn(self, answers: dict[str, bool]) -> None:
        now = self._clock()
        for song, saved in answers.items():
            held = self._held.get(song)
            if held is None or now >= held[1]:
                self._keep(song, saved, now)

    def _keep(self, track_id: str, saved: bool, now: float) -> None:
        self._known[track_id] = (saved, now)
        self._known.move_to_end(track_id)
        while len(self._known) > LIMIT:
            self._known.popitem(last=False)

    def asked(self, track_ids: Iterable[str]) -> None:
        now = self._clock()
        self._asked = {song: at for song, at in self._asked.items() if now - at < ASK_AGAIN_SECONDS}
        self._asked |= dict.fromkeys(track_ids, now)

    def is_new(self, track_id: str) -> bool:
        """Not known, and not just asked in vain. Spotify may have no answer about a song, for example a local file."""
        at = self._asked.get(track_id)
        return self.of(track_id) is None and (at is None or self._clock() - at >= ASK_AGAIN_SECONDS)

    def worth_asking(self, state: PlaybackSnapshot) -> list[str]:
        """The playing song first, then those near it, as far as they are known before the queue is."""
        songs: list[str | None] = []
        if can_have_heart(state):
            item = state.raw.get("item") if isinstance(state.raw, dict) else None
            songs = [state.item_id, item.get("id") if isinstance(item, dict) else None, linked_from(item)]
        near = self.around()
        if near is not None:
            songs += [near.item_id if can_have_heart(near) else None, *neighbours(near)]
        songs += neighbours(state)
        ids = dict.fromkeys(one for song in songs if song for one in self.ids(song))
        return list(ids)[:MOST_IDS]


def can_have_heart(state: PlaybackSnapshot) -> bool:
    return bool(state.item_id) and not is_episode({"uri": state.item_uri})


def neighbours(state: PlaybackSnapshot | None) -> list[str]:
    """The next song, the one before, and those that come later. Without episodes."""
    if state is None:
        return []
    tracks: list[dict[str, Any] | None] = [state.next_track, state.previous_track, *state.upcoming]
    return [track["id"] for track in tracks if track is not None and track.get("id") and not is_episode(track)]
