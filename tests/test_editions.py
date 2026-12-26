"""The queue names one edition of a song, and Spotify plays another one with another id and cover."""

import asyncio

import httpx
import pytest

from app import background, runtime
from app.broker import ConnectionBroker
from app.config import Settings
from app.editions import Editions, same_recording
from app.library_payloads import build_library_page_payload
from app.models import PlaybackSnapshot
from app.spotify import SpotifyClient, compact_track_preview, normalize_playback

LIST = "spotify:playlist:one"
NAMES = {"live-old": "Rain - Live", "live-new": "Rain (Live)"}


def track(name, **more):
    return {
        "type": "track",
        "id": name,
        "uri": f"spotify:track:{name}",
        "name": NAMES.get(name, f"Song {name}"),
        "artists": [{"name": "Artist"}],
        "album": {"name": f"Album {name}", "uri": f"spotify:album:{name}", "images": [{"url": f"https://i.scdn.co/image/{name}"}]},
        "duration_ms": 180_000,
    } | more


class Bridge:
    """A broker and a client in front of a Spotify that counts its requests."""

    def __init__(self):
        self.asked, self.answers, self.status = [], {}, 200
        settings = Settings(_env_file=None, SPOTIFY_CLIENT_ID="i", SPOTIFY_CLIENT_SECRET="s", SPOTIFY_REFRESH_TOKEN="r")
        self.client = SpotifyClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(self.answer)))
        self.client._access_token, self.client._token_expires_at = "t", float("inf")
        self.broker = ConnectionBroker(settings)
        self.broker.set_edition_lookup(self.client.playable_track, allowed=self.client.may_ask_extras)

    def answer(self, request):
        assert dict(request.url.params) == {"market": "from_token"}
        name = request.url.path.rsplit("/", 1)[-1]
        self.asked.append(name)
        return httpx.Response(self.status, json=self.answers.get(name, track(name)))

    async def play(self, name, following=None, **item):
        state = normalize_playback(
            {
                "is_playing": True,
                "progress_ms": 30_000,
                "item": track(name, **item),
                "context": {"type": "playlist", "uri": LIST},
            }
        )
        state.next_track = compact_track_preview(track(following)) if following else None
        await self.broker.publish_if_changed(state)
        await asyncio.gather(*self.broker._background_tasks)
        return self.around()

    def around(self):
        state = self.broker.current_state
        return tuple(near and near["id"] for near in (state.previous_track, state.next_track))


@pytest.fixture
def bridge():
    return Bridge()


async def test_one_question_gives_the_edition_that_will_play(bridge):
    bridge.answers["live-old"] = track("live-new", linked_from={"id": "live-old"})
    for _ in range(3):
        assert await bridge.play("a", "live-old") == (None, "live-new")
    following = bridge.broker.current_state.next_track
    assert following == compact_track_preview(track("live-new"))
    assert bridge.asked == ["live-old"]
    # The next song is then exactly the announced one, and the way back knows it too.
    assert await bridge.play("live-new", "b") == ("a", "b")
    assert await bridge.play("b", "c") == ("live-new", "c")
    assert await bridge.play("d", "live-old") == ("b", "live-new")
    assert bridge.asked == ["live-old", "b", "c"]


async def test_the_state_does_not_wait_for_the_answer(bridge):
    gate = asyncio.Event()

    async def slow(_track_id):
        await gate.wait()
        return compact_track_preview(track("live-new"))

    bridge.broker.set_edition_lookup(slow, allowed=lambda: True)
    state = normalize_playback({"is_playing": True, "item": track("a")})
    state.next_track = compact_track_preview(track("live-old"))
    await bridge.broker.publish_if_changed(state)
    version = bridge.broker.version
    assert bridge.around() == (None, "live-old")
    gate.set()
    await asyncio.gather(*bridge.broker._background_tasks)
    assert (bridge.around(), bridge.broker.version) == ((None, "live-new"), version + 1)


async def test_a_song_that_plays_as_itself_changes_nothing(bridge):
    await bridge.play("a", "b")
    version = bridge.broker.version
    await bridge.play("a", "b")
    assert (bridge.around(), bridge.asked, bridge.broker.version) == ((None, "b"), ["b"], version)


async def test_no_question_while_spotify_wants_a_pause(bridge):
    limiter = bridge.client._rate_limiter_for("playback")
    limiter.record_response(429, "60")
    for _ in range(2):
        assert await bridge.play("a", "b") == (None, "b")
    assert bridge.asked == []
    limiter._blocked_until = 0.0
    await bridge.play("a", "b")
    assert bridge.asked == ["b"]


async def test_a_limit_on_the_question_does_not_hold_up_the_playback(bridge):
    bridge.status = 429
    await bridge.play("a", "b")
    await bridge.play("b", "c")
    assert bridge.asked == ["b"]
    for path in ("/me/player", "/me/tracks/contains"):
        assert bridge.client._rate_limiter_for(bridge.client._rate_limit_group("GET", path)).wait_seconds() == 0


@pytest.mark.parametrize("status, asked", [(500, ["b", "c"]), (404, ["b", "c"]), (403, ["b"])])
async def test_without_an_answer_the_song_stays_as_it_was(bridge, status, asked):
    bridge.status = status
    for _ in range(2):
        assert await bridge.play("a", "b") == (None, "b")
    assert await bridge.play("b", "c") == ("a", "c")
    assert (bridge.asked, bridge.broker.last_spotify_error) == (asked, None)


async def test_what_played_teaches_the_edition_without_a_question(bridge):
    bridge.broker.set_edition_lookup(None, allowed=lambda: True)
    assert await bridge.play("a", "live-old") == (None, "live-old")
    assert await bridge.play("live-new", "b") == ("a", "b")
    assert await bridge.play("a", "live-old") == (None, "live-new")


async def test_linked_from_in_the_playback_teaches_it_too(bridge):
    bridge.broker.set_edition_lookup(None, allowed=lambda: True)
    await bridge.play("y", "b", linked_from={"id": "x"})
    assert await bridge.play("b", "x") == ("y", "y")


async def test_the_player_is_right_when_the_answer_was_wrong(bridge):
    bridge.answers["live-old"] = track("live-new")
    assert await bridge.play("a", "live-old") == (None, "live-new")
    await bridge.play("live-old", "b")
    await bridge.play("b", "c")
    assert await bridge.play("d", "live-old") == ("b", "live-old")


async def test_two_editions_are_one_song_in_the_history(bridge):
    bridge.broker.set_edition_lookup(None, allowed=lambda: True)
    await bridge.play("a", "live-old")
    await bridge.play("live-old", "b")
    assert await bridge.play("live-new", "b") == ("a", "b")
    assert await bridge.play("b", "c") == ("live-new", "c")
    # Back to the other edition is a step back, not a new song.
    bridge.broker.mark_back_transition_expected()
    assert await bridge.play("live-old") == ("a", "b")


async def test_two_editions_in_a_row_in_the_list_are_two_steps(bridge):
    bridge.broker.set_edition_lookup(None, allowed=lambda: True)
    await bridge.play("a", "live-old")
    await bridge.play("live-old", "live-new")
    await bridge.play("live-new", "b")
    assert [song["id"] for song in bridge.broker._history._past] == ["a", "live-old"]


async def test_a_queue_with_the_other_edition_is_not_a_late_one(bridge):
    async def queue():
        return {"currently_playing": track("live-old"), "queue": [track("b")]}

    bridge.client.queue = queue
    state = normalize_playback({"item": track("live-new")})
    assert (await bridge.client.next_queue_track(state))["id"] == "b"


async def test_lists_show_the_edition_and_start_with_their_own(monkeypatch, bridge):
    bridge.broker.editions.learn("live-old", compact_track_preview(track("live-new")))
    monkeypatch.setattr(runtime, "broker", bridge.broker)

    class Client:
        async def saved_tracks(self, **_options):
            return {"items": [{"track": track("live-old")}, {"track": track("b")}], "limit": 2, "offset": 0, "total": 2}

    page = await build_library_page_payload(Client(), request_id=None, page=0, kind="saved_tracks", offset=0, limit=2)
    first, second = page["items"]
    assert (first["uri"], first["title"]) == ("spotify:track:live-old", "Rain (Live)")
    assert "live-new" in str(first) and "image/live-old" not in str(first)
    assert (second["uri"], second["title"]) == ("spotify:track:b", "Song b")


@pytest.mark.parametrize(
    "change, same",
    [
        ({}, True),
        ({"title": "RAIN  live"}, True),
        ({"title": "Rain"}, False),
        ({"title": "Rain (Live 2)"}, False),
        ({"title": None}, False),
        ({"artists": ["Another"]}, False),
        ({"artists": []}, False),
        ({"duration_ms": 182_000}, True),
        ({"duration_ms": 190_000}, False),
        ({"duration_ms": None}, False),
    ],
)
def test_what_counts_as_the_same_recording(change, same):
    one, other = (compact_track_preview(track(name)) for name in ("live-old", "live-new"))
    assert same_recording(one, other | change) is same


def test_names_of_signs_only_are_never_equal():
    one, other = (compact_track_preview(track(name) | {"name": sign}) for name, sign in (("a", "÷"), ("b", "+")))
    assert not same_recording(one, other)


def test_the_memory_is_bounded_and_keeps_what_is_used():
    editions = Editions(limit=2)
    for name in ("a", "b"):
        editions.learn(name, compact_track_preview(track(name + "2")))
    editions.resolve(compact_track_preview(track("a")))
    editions.learn("c", compact_track_preview(track("c2")))
    assert [editions.knows(name) for name in ("a", "b", "c")] == [True, False, True]


def test_odd_states_teach_nothing():
    editions = Editions()
    editions.observe(PlaybackSnapshot(), None)
    editions.observe(PlaybackSnapshot(item_id="a", raw={"item": {"linked_from": "odd"}}), {"id": "a"})
    assert len(editions) == 0


async def test_the_running_bridge_asks_through_its_client(monkeypatch):
    seen = {}
    monkeypatch.setattr(runtime.broker, "set_edition_lookup", lambda lookup, allowed: seen.update(lookup=lookup, allowed=allowed))
    monkeypatch.setattr(type(runtime.spotify), "spotify_configured", property(lambda _self: False))

    async def nothing():
        return None

    for owner, name in ((runtime.broker, "start"), (runtime.broker, "stop"), (runtime.spotify, "close")):
        monkeypatch.setattr(owner, name, nothing)
    async with background.lifespan(None):
        pass
    assert seen == {"lookup": runtime.spotify.playable_track, "allowed": runtime.spotify.may_ask_extras}
