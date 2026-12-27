"""The end of a playlist that repeats, and one song under two ids."""

import httpx
import pytest

from app import library_payloads, skips
from app.broker import StatePoller
from app.context_starts import KEEP_SECONDS, ContextStarts
from app.library_payloads import build_library_page_payload, first_songs
from app.spotify import normalize_playback
from slow_spotify import Bridge, SlowSpotify
from test_play_history import LIST, song, track
from test_upcoming import ids, line, previews


@pytest.fixture(autouse=True)
def short_pauses(monkeypatch):
    monkeypatch.setattr(skips, "CHECK_PAUSES", tuple(pause / 5 for pause in skips.CHECK_PAUSES))


ROUND = list("abcdef") * 3
ENDS = (5, 11, 17)


async def bridge(monkeypatch, at=0, **spotify):
    options = {"latency": 0.01, "songs": ROUND, "ends": ENDS, "repeat": "context"} | spotify
    made = Bridge(monkeypatch, SlowSpotify(**options))
    made.spotify.moves[0] = (float("-inf"), at)
    await made.start()
    return made


def shown(made):
    state = made.broker.current_state
    return state.item_id, (state.next_track or {}).get("id"), ids(state.upcoming)


async def poll(made):
    await StatePoller(made.client.current_playback, made.broker, 5).poll_once()


async def open_list(made, names="abcdef", limit=6):
    async def playlist_tracks(*_args, **_options):
        return {"items": [{"track": track(name)} for name in names[:limit]], "limit": limit, "offset": 0, "total": len(names)}

    async def playlist_name(_id):
        return "List"

    made.client.playlist_tracks, made.client.playlist_name = playlist_tracks, playlist_name
    await build_library_page_payload(
        made.client, request_id=None, page=0, kind="playlist_tracks", offset=0, limit=limit, parent_uri=LIST
    )


async def test_a_list_that_the_knob_opened_goes_on_from_its_start(monkeypatch):
    made = await bridge(monkeypatch, at=3)
    await open_list(made)
    made.spotify.asked.clear()
    await poll(made)
    assert shown(made) == ("d", "e", ["f", "a", "b"])
    await made.press("next")
    assert shown(made) == ("e", "f", ["a", "b", "c"])
    await made.press("next")
    assert shown(made) == ("f", "a", ["b", "c", "d"])
    # No request for the list itself.
    assert not [path for path in made.spotify.paths() if "playlists" in path]


async def test_quick_skips_over_the_end_and_back(monkeypatch):
    made = await bridge(monkeypatch, at=4)
    await open_list(made)
    await poll(made)
    made.mqtt.sent.clear()
    await made.press("next", "next", "next")
    assert shown(made) == ("b", "c", ["d", "e", "f"])
    assert made.broker.current_state.previous_track["id"] == "a"
    assert [state[1:] for state in made.states()] == [("b", "c")]
    await made.press("previous", "previous")
    assert shown(made)[0] == "f"


async def test_the_song_after_the_last_one_is_remembered(monkeypatch):
    made = await bridge(monkeypatch, at=5)
    assert shown(made) == ("f", None, [])
    await made.press("next")
    assert shown(made) == ("a", "b", ["c", "d", "e"])
    await made.press(*["next"] * 4)
    # What followed the first song may have been put there by somebody, so only the first one is certain.
    assert shown(made) == ("e", "f", ["a"])
    await made.press("next")
    await made.press("next")
    assert shown(made)[0] == "a"
    await made.press(*["next"] * 4)
    assert shown(made) == ("e", "f", ["a", "b", "c"])


async def test_a_song_that_somebody_added_is_not_taken_for_the_list(monkeypatch):
    songs = [*"abcdef", "a", "q", *"bcdef", *"abcdef"]
    made = await bridge(monkeypatch, at=5, songs=songs, ends=(5, 12, 18))
    await made.press("next")
    assert shown(made) == ("a", "q", ["b", "c", "d"])
    await made.press(*["next"] * 6)
    assert shown(made) == ("f", "a", [])
    await made.press("next")
    assert shown(made) == ("a", "b", ["c", "d", "e"])


async def test_an_added_song_at_the_end_comes_before_the_start(monkeypatch):
    made = await bridge(monkeypatch, at=4, songs=[*"abcdef", "q", *"abcdef"], ends=(6, 12))
    await open_list(made)
    await poll(made)
    assert shown(made) == ("e", "f", ["q", "a", "b"])


@pytest.mark.parametrize("repeat, shuffle", [("off", False), ("track", False), ("context", True), ("context", None)])
async def test_only_a_repeated_list_in_its_order_begins_again(monkeypatch, repeat, shuffle):
    made = await bridge(monkeypatch, at=5, repeat=repeat)
    await open_list(made)
    made.spotify.shuffle = shuffle
    await poll(made)
    assert shown(made) == ("f", None, [])


async def test_one_repeated_song_stays_as_spotify_names_it(monkeypatch):
    made = await bridge(monkeypatch, songs=list("ffff"), ends=(), repeat="track")
    await open_list(made)
    await poll(made)
    assert shown(made) == ("f", "f", [])


async def test_a_short_list_never_names_the_same_song_twice(monkeypatch):
    made = await bridge(monkeypatch, at=1, songs=list("abcabc"), ends=(2, 5))
    await open_list(made, names="abc")
    await poll(made)
    assert shown(made) == ("b", "c", ["a"])


async def test_with_no_known_start_the_song_before_is_no_answer(monkeypatch):
    """Spotify can give an older answer. The current song stays until the real one is there."""
    made = await bridge(monkeypatch, at=4)
    await made.press("next")
    assert shown(made) == ("f", None, [])
    real, old = made.spotify.act, []

    def act(path, request):
        answer = real(path, request)
        if path == "/me/player" and not old:
            old.append(1)
            return httpx.Response(200, json=answer.json() | {"item": track("e")})
        return answer

    made.spotify.act = act
    made.mqtt.sent.clear()
    await made.press("next")
    assert [state[1:] for state in made.states()] == [("a", "b")]


async def test_a_playlist_started_from_the_knob_tells_its_first_song(monkeypatch):
    made = await bridge(monkeypatch, at=0, songs=list("xyz") + ROUND, ends=(8, 14, 20))
    real = made.spotify.act

    def act(path, request):
        if path == "/me/player/play":
            made.spotify.moves.append((0.0, 3))
            return httpx.Response(204)
        answer = real(path, request)
        if path == "/me/player" and made.spotify.moves[-1][1] < 3:
            return httpx.Response(200, json=answer.json() | {"context": {"type": "playlist", "uri": "spotify:playlist:other"}})
        return answer

    made.spotify.act = act
    await made.broker.publish_if_changed(await made.client.current_playback(), force=True)
    await made.press(("select_source", {"uri": LIST}))
    assert shown(made)[0] == "a"
    await made.press(*["next"] * 4)
    assert shown(made) == ("e", "f", ["a"])


def test_a_changed_or_old_list_is_forgotten():
    now, version = [0.0], ["one"]
    starts = ContextStarts(clock=lambda: now[0])
    starts.version_of = lambda _uri: version[0]
    starts.read(LIST, previews(*"abcdef"))
    assert ids(starts.songs(LIST)) == list("abcd")
    version[0] = None  # The playlists are not read yet, or this one is not among them.
    assert ids(starts.songs(LIST)) == list("abcd")
    version[0] = "two"
    assert starts.songs(LIST) == []
    starts.played(line("a", *"bcd"))
    assert ids(starts.songs(LIST)) == ["a"]
    now[0] = KEEP_SECONDS + 1
    assert starts.songs(LIST) == []


def test_the_first_songs_of_a_page_stop_at_an_uncertain_one():
    def page(*entries):
        return {"items": [{"track": entry} for entry in entries]}

    assert ids(first_songs(page(track("a"), track("b") | {"is_playable": False}, track("c"), None, track("d")))) == ["a", "c"]
    assert ids(first_songs(page(track("a"), track("b") | {"is_local": True}, track("c")))) == ["a"]
    assert first_songs(None) == []


async def test_the_version_comes_from_the_playlists_that_are_read_anyway(monkeypatch):
    monkeypatch.setattr(library_payloads.read_playlists, "items", [{"uri": LIST, "snapshot_id": "s1"}])
    assert library_payloads.playlist_version(LIST) == "s1"
    assert library_payloads.playlist_version("spotify:playlist:none") is None


# One song under two ids


def twin(**proof):
    """The queue names "b", and "B" plays."""
    other = track("B") | {"name": "Song b (Other Name)", "artists": [{"name": "Artist"}, {"name": "Guest"}]}
    return other | proof


CODE = {"external_ids": {"isrc": "XX-AAA-00-00001"}}


@pytest.mark.parametrize("proof", [CODE, {"linked_from": {"id": "b"}}])
async def test_the_song_keeps_the_name_it_was_announced_with(monkeypatch, proof):
    made = await bridge(monkeypatch, plays={"b": twin(**proof)})
    made.spotify.queued["b"] = track("b") | {"external_ids": {"isrc": "XXAAA0000001"}}
    await poll(made)
    for _ in range(2):
        announced = made.broker.current_state.next_track
        await made.press("next")
        state = made.broker.current_state
        seen = {"id": state.item_id, "title": state.title, "artists": state.artists, "album_art_id": state.album_art_id}
        assert seen == {key: announced[key] for key in seen}
        assert shown(made) == ("b", "c", ["d", "e", "f"])
        await poll(made)
        assert shown(made)[0] == "b"
        await made.press("next")
        assert made.broker.current_state.previous_track["title"] == "Song b"
        await made.press("previous")
        assert (shown(made)[0], made.broker.current_state.title) == ("b", "Song b")
        await made.press("previous")
        assert shown(made)[:2] == ("a", "b")


@pytest.mark.parametrize("code", [None, "XXAAA0000002"])
async def test_without_a_proof_it_stays_another_song(monkeypatch, code):
    other = twin(**({"external_ids": {"isrc": code}} if code else {}))
    made = await bridge(monkeypatch, plays={"b": other})
    made.spotify.queued["b"] = track("b") | {"external_ids": {"isrc": "XXAAA0000001"}}
    await poll(made)
    await made.press("next")
    assert (shown(made)[0], made.broker.current_state.title) == ("B", "Song b (Other Name)")


async def test_an_edition_known_before_the_skip_stays_the_one_that_plays(monkeypatch):
    made = await bridge(monkeypatch, plays={"b": twin(**CODE)})
    made.spotify.queued["b"] = track("b") | CODE
    made.broker.editions.learn("b", normal_preview(twin()))
    await poll(made)
    assert shown(made)[1] == "B"
    await made.press("next")
    assert shown(made)[0] == "B"


async def test_the_answer_with_the_title_that_was_asked_for_keeps_it_when_the_player_names_it_differently(monkeypatch):
    """Seen on 27 December: /tracks/b gives id "B" with the title of "b"; the player names "B" differently."""
    made = await bridge(monkeypatch, plays={"b": twin(**CODE)})
    made.spotify.queued["b"] = track("b") | CODE
    made.broker.editions.learn("b", normal_preview(track("b") | {"id": "B", "uri": "spotify:track:B"}))
    await poll(made)
    for _ in range(2):
        announced = made.broker.current_state.next_track
        assert (announced["id"], announced["title"]) == ("B", "Song b")
        await made.press("next")
        assert (shown(made)[0], made.broker.current_state.title) == ("B", "Song b")
        await poll(made)
        assert (shown(made)[0], made.broker.current_state.title) == ("B", "Song b")
        await made.press("next")
        assert made.broker.current_state.previous_track["title"] == "Song b"
        await made.press("previous")
        await made.press("previous")


def normal_preview(item):
    from app.spotify import compact_track_preview

    return compact_track_preview(item)


async def test_two_listed_songs_with_one_code_stay_two(monkeypatch):
    made = await bridge(monkeypatch, songs=["a", "b", "B", "c"], ends=(), plays={"B": twin(**CODE)})
    made.spotify.queued = {"b": track("b") | CODE, "B": twin(**CODE)}
    await poll(made)
    await made.press("next")
    await made.press("next")
    assert shown(made)[0] == "B"


def test_the_codes_and_marks_stay_inside_the_bridge():
    state = normalize_playback({"item": track("a")})
    state.queue_codes, state.queue_left = {"a": "x"}, 2
    assert not {"queue_codes", "queue_left", "queue_known"} & set(state.model_dump())
    assert song("a").queue_left is None
