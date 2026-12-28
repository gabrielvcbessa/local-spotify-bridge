"""Which edition of a song Spotify really plays.

The same recording can be on several albums, each time with another id and another cover. The queue and the
playlists name the edition that was put there; Spotify plays the one that is available in the country of the
account. Asking for a song with a market gives that edition ("track relinking" in Spotify's documentation).

The bridge learns it in three ways: from `linked_from` when Spotify sends it, from what played instead of the
announced song, and from one question for each new next song. An unknown song stays as it is.
"""

import time
import unicodedata
from collections import OrderedDict
from typing import Any

from .models import CompactPage, PlaybackSnapshot


LIMIT = 500
# Spotify can offer another edition one day.
KEEP_SECONDS = 30 * 24 * 3600.0
SAME_LENGTH_MS = 3_000
# These belong to the place where the song was played, not to the edition.
_NOT_EDITION = ("context_type", "context_uri")

Track = dict[str, Any]


class Editions:
    def __init__(self, limit: int = LIMIT) -> None:
        self._limit = limit
        # Id in the list -> the song that plays. A song that plays as itself is known too.
        self._plays: OrderedDict[str, Track] = OrderedDict()
        # Id that plays -> the song in the queue under whose name it is shown.
        self._shown_as: OrderedDict[str, Track] = OrderedDict()
        self._learned_at: dict[str, float] = {}
        self._codes: dict[str, str] = {}
        self._playing: str | None = None
        # The next song and those after it.
        self._announced: list[Track] = []

    def __len__(self) -> int:
        return len(self._plays)

    def knows(self, track_id: str) -> bool:
        return track_id in self._plays

    def other_ids(self, track_id: str) -> list[str]:
        """The ids that stand for the same recording: what plays for this one, and for what this one plays."""
        plays = (self._plays.get(track_id) or {}).get("id")
        asked = [song for song, track in self._plays.items() if track["id"] in (track_id, plays)]
        shown = [song for song, track in self._shown_as.items() if track.get("id") == track_id]
        return [song for song in (plays, *asked, *shown) if song and song != track_id]

    def learn(self, track_id: str | None, plays: Track) -> None:
        if not track_id or not plays.get("id"):
            return
        self._plays[track_id] = {key: value for key, value in plays.items() if key not in _NOT_EDITION}
        self._plays.move_to_end(track_id)
        self._learned_at[track_id] = time.time()
        while len(self._plays) > self._limit:
            self._learned_at.pop(self._plays.popitem(last=False)[0], None)

    def remember(self, now: float) -> dict[str, Any]:
        entries = {
            song: {"plays": track, "at": int(self._learned_at.get(song, now))} for song, track in self._plays.items()
        }
        for song, track in self._shown_as.items():
            entries.setdefault(song, {"at": int(now)})["shown_as"] = track
        return entries

    def restore(self, entries: dict[str, Any], now: float) -> None:
        for song, entry in list(entries.items())[-self._limit :]:
            if not isinstance(entry.get("at"), int | float) or not 0 <= now - entry["at"] < KEEP_SECONDS:
                continue
            for name, known in (("plays", self._plays), ("shown_as", self._shown_as)):
                track = entry.get(name)
                if isinstance(track, dict) and isinstance(track.get("id"), str) and song not in known:
                    known[song] = track
                    self._learned_at[song] = entry["at"]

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
            self._codes = state.queue_codes

    def as_announced(self, state: PlaybackSnapshot) -> PlaybackSnapshot:
        """The song under the name with which it was announced, when Spotify proves that it is the same one.

        The proof is `linked_from`, or an equal ISRC, the code of a recording. Without this a skip would show
        the announced song first and another title, id and cover a moment later.
        """
        item = state.raw.get("item") if isinstance(state.raw, dict) else None
        if not state.item_id or not isinstance(item, dict):
            return state
        shown = self._shown_as.get(state.item_id)
        if shown is None and all(track.get("id") != state.item_id for track in self._announced):
            code, asked = recording_code(item), linked_from(item)
            shown = next(
                (
                    track
                    for track in self._announced
                    if track.get("id")
                    and (
                        track["id"] == asked
                        or (code and self._codes.get(track["id"]) == code)
                        or (self._playable(track["id"]) or {}).get("id") == state.item_id
                    )
                ),
                None,
            )
            if shown is None:
                return state  # Not proven.
            # What the knob was told: the played edition, when it was known. Its answer can carry the title of
            # the edition that was asked for, while the player names the same id differently.
            shown = self.resolve(shown) or shown
            self._shown_as[state.item_id] = shown
            while len(self._shown_as) > self._limit:
                self._shown_as.popitem(last=False)
        if shown is None:
            return state
        self.learn(shown["id"], shown)  # From now on it keeps this name, also when it is announced again.
        return state.model_copy(
            update={
                "item_id": shown["id"],
                "item_uri": shown.get("uri"),
                "title": shown.get("title"),
                "artists": shown.get("artists") or [],
                "album": shown.get("album"),
                "album_art_url": shown.get("album_art_url"),
                "album_art_id": shown.get("album_art_id"),
                "knob_art_version": shown.get("album_art_id"),
            }
        )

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


def recording_code(item: Any) -> str | None:
    """The ISRC of a song as Spotify sends it. The documentation calls the field deprecated, so it can be missing."""
    codes = item.get("external_ids") if isinstance(item, dict) else None
    code = codes.get("isrc") if isinstance(codes, dict) else None
    return code.replace("-", "").strip().upper() or None if isinstance(code, str) else None


def is_episode(track: Any) -> bool:
    """Of a podcast. It has one id and no editions, and it cannot be in the liked songs."""
    uri = track.get("uri") if isinstance(track, dict) else None
    return isinstance(uri, str) and uri.startswith("spotify:episode:")


def same_recording(one: Track, other: Track) -> bool:
    """Equal names but for the punctuation ("Song - Live", "Song (Live)"), the same artists and length."""
    if is_episode(one) or is_episode(other):
        return bool(one.get("uri") == other.get("uri"))  # The daily news has the same name every day.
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
    if is_episode(one) or is_episode(other):
        return False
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
