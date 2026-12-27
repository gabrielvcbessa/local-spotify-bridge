"""Which edition of a song Spotify really plays.

The same recording can be on several albums, each time with another id and another cover. The queue and the
playlists name the edition that was put there; Spotify plays the one that is available in the country of the
account. Asking for a song with a market gives that edition ("track relinking" in Spotify's documentation).

The bridge learns it in three ways: from `linked_from` when Spotify sends it, from what played instead of the
announced song, and from one question for each new next song. An unknown song stays as it is.
"""

import unicodedata
from collections import OrderedDict
from typing import Any

from .models import CompactPage, PlaybackSnapshot


LIMIT = 500
SAME_LENGTH_MS = 3_000
# These belong to the place where the song was played, not to the edition.
_NOT_EDITION = ("context_type", "context_uri")

Track = dict[str, Any]


class Editions:
    def __init__(self, limit: int = LIMIT) -> None:
        self._limit = limit
        # Id in the list -> the song that plays. A song that plays as itself is known too.
        self._plays: OrderedDict[str, Track] = OrderedDict()
        self._playing: str | None = None
        # The next song and those after it.
        self._announced: list[Track] = []

    def __len__(self) -> int:
        return len(self._plays)

    def knows(self, track_id: str) -> bool:
        return track_id in self._plays

    def learn(self, track_id: str | None, plays: Track) -> None:
        if not track_id or not plays.get("id"):
            return
        self._plays[track_id] = {key: value for key, value in plays.items() if key not in _NOT_EDITION}
        self._plays.move_to_end(track_id)
        while len(self._plays) > self._limit:
            self._plays.popitem(last=False)

    def observe(self, state: PlaybackSnapshot, playing: Track | None) -> None:
        """Take a state as Spotify sent it, and the song in it in the form of `next_track`."""
        if not state.item_id or playing is None:
            return
        if state.item_id != self._playing:
            if all(track.get("id") != state.item_id for track in self._announced):
                announced = next((track for track in self._announced if same_recording(track, playing)), None)
                if announced is not None:
                    self.learn(announced.get("id"), playing)
            if self.knows(state.item_id):
                self.learn(state.item_id, playing)  # It plays as itself, whatever was known.
            self.learn(linked_from(state.raw.get("item") if isinstance(state.raw, dict) else None), playing)
            self._playing, self._announced = state.item_id, []
        if state.next_track:
            self._announced = [state.next_track, *state.upcoming]

    def resolve(self, track: Track | None) -> Track | None:
        """The same track with the fields of the edition that will play."""
        plays = self._playable(track.get("id")) if track else None
        return track if plays is None else {key: plays.get(key, value) for key, value in track.items()}

    def dress(self, page: CompactPage) -> CompactPage:
        """Title and cover as they will play. Id and uri stay, because the list is started with them."""
        for item in page.items:
            plays = self._playable(item.id)
            if plays is not None:
                item.title = plays.get("title") or item.title
                item.image_url = plays.get("album_art_url") or item.image_url
        return page

    def _playable(self, track_id: str | None) -> Track | None:
        plays = self._plays.get(track_id) if track_id else None
        if plays is None:
            return None
        self._plays.move_to_end(track_id)
        return None if plays["id"] == track_id else plays


def linked_from(item: Any) -> str | None:
    """The id that was asked for, when Spotify gave another edition."""
    link = item.get("linked_from") if isinstance(item, dict) else None
    return link.get("id") if isinstance(link, dict) else None


def same_recording(one: Track, other: Track) -> bool:
    """Equal names but for the punctuation ("Song - Live", "Song (Live)"), the same artists and length."""
    name = _plain(one.get("title"))
    if not name or name != _plain(other.get("title")):
        return False
    artists = [{_plain(artist) for artist in track.get("artists") or []} for track in (one, other)]
    if not artists[0] or artists[0] != artists[1]:
        return False
    lengths = (one.get("duration_ms"), other.get("duration_ms"))
    return None not in lengths and abs(lengths[0] - lengths[1]) <= SAME_LENGTH_MS


def similar_name(one: Track, other: Track) -> bool:
    """Weaker, for a song that is expected in this place: "Song" and "Song (feat. X)", with an artist in common."""
    names = sorted((_plain(one.get("title")), _plain(other.get("title"))), key=len)
    artists = [{_plain(artist) for artist in track.get("artists") or []} for track in (one, other)]
    return bool(names[0] and f"{names[1]} ".startswith(f"{names[0]} ") and artists[0] & artists[1])


def _plain(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    words = "".join(
        letter if unicodedata.category(letter)[0] in "LMN" else " "
        for letter in unicodedata.normalize("NFKC", text).casefold()
    )
    return " ".join(words.split())
