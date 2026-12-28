"""The songs after the next one: from the queue answer that the bridge has anyway, to the knob."""

import asyncio
import json

import httpx
import pytest

from app import runtime, scene
from app.art import ArtOptions
from app.broker import ConnectionBroker, states_are_meaningfully_different
from app.config import Settings
from app.cover_pictures import state_covers
from app.knob import knob_snapshot
from app.spotify import SpotifyClient, compact_track_preview
from test_cover_pictures import FOUR, ONE, THREE, TWO, Bench, ahead, until
from test_cover_pictures import song as pictured
from test_play_history import image, song, track

FIVE, SIX, SEVEN = "e" * 40, "f" * 40, "7" * 40


def previews(*names):
    return [compact_track_preview(track(name)) for name in names]


def line(name, *following, **options):
    state = song(name, following[0] if following else None, **options)
    state.upcoming = previews(*following[1:])
    return state


def ids(tracks):
    return [item["id"] for item in tracks]


class Spotify:
    """A client in front of a Spotify that counts its requests."""

    def __init__(self, item, playing, queue, status=200):
        self.item, self.playing, self.queue, self.status, self.asked = item, playing, queue, status, []
        settings = Settings(_env_file=None, SPOTIFY_CLIENT_ID="i", SPOTIFY_CLIENT_SECRET="s", SPOTIFY_REFRESH_TOKEN="r")
        self.client = SpotifyClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(self.answer)))
        self.client._access_token, self.client._token_expires_at = "t", float("inf")

    def answer(self, request):
        path = request.url.path.removeprefix("/v1")
        self.asked.append(path)
        if path == "/me/player":
            return httpx.Response(200, json={"is_playing": True, "item": track(self.item), "device": {"id": "d"}})
        if path == "/me/player/queue":
            queue = [track(entry) if isinstance(entry, str) else entry for entry in self.queue]
            playing = track(self.playing) if self.playing else None
            return httpx.Response(self.status, json={"currently_playing": playing, "queue": queue})
        return httpx.Response(200, json=[False])


EPISODE = {"type": "episode", "id": "e", "name": "Talk"}
OTHER = {"type": "chapter", "id": "o", "name": "One"}


@pytest.mark.parametrize(
    "playing, queue, following, upcoming",
    [
        ("a", ["b", "c", "d", "e", "f"], "b", ["c", "d", "e"]),
        ("a", ["b", "c"], "b", ["c"]),
        ("a", ["b"], "b", []),
        ("a", [], None, []),
        ("a", ["b", "c", EPISODE, "d"], "b", ["c", "e", "d"]),
        ("a", [EPISODE, "b", "c"], "e", ["b", "c"]),
        # The first entry that nobody can name, or that Spotify repeats, ends the list.
        ("a", ["b", "c", OTHER, "d"], "b", ["c"]),
        ("a", ["b", None, "c"], "b", []),
        ("a", [OTHER, "b", "c"], None, []),
        ("a", ["b", "a", "c"], "b", []),
        ("a", ["b", "c", "b", "c"], "b", ["c"]),
        ("a", ["a", "a", "a"], "a", []),
        ("a", ["a", "b", "c"], "a", []),
        # After "next" the queue can still belong to the song before, or to a later one.
        ("z", ["a", "b", "c", "d", "e"], "b", ["c", "d", "e"]),
        ("z", ["y", "x"], None, []),
        # Nobody says to which song this queue belongs.
        (None, ["b", "c"], "b", []),
    ],
)
async def test_the_songs_after_the_next_one(playing, queue, following, upcoming):
    spotify = Spotify("a", playing, queue)
    state = await spotify.client.current_playback()
    assert (state.next_track and state.next_track["id"], ids(state.upcoming)) == (following, upcoming)
    assert sorted(spotify.asked) == ["/me/player", "/me/player/queue", "/me/tracks/contains"]


async def test_without_a_queue_nothing_is_upcoming():
    assert (await Spotify("a", "a", ["b", "c"], status=403).client.current_playback()).upcoming == []


async def test_a_new_song_never_comes_with_the_list_of_the_old_one():
    broker = ConnectionBroker(Settings(_env_file=None))
    sent = []

    async def publish(_event, state, **_options):
        sent.append((state.item_id, state.next_track and state.next_track["id"], ids(state.upcoming)))

    broker.publish = publish
    for spotify in (
        Spotify("a", "a", ["b", "c", "d", "e"]),
        Spotify("b", "a", ["b", "c", "d", "e"]),  # The queue is late.
        Spotify("c", "a", ["x"]),  # It says nothing about this song.
        Spotify("d", "d", [], status=500),
        Spotify("d", "d", ["e", "f"]),
    ):
        broker.mark_forward_transition_expected()
        await broker.publish_if_changed(await spotify.client.current_playback(), force=True)
    assert sent == [
        ("a", "b", ["c", "d", "e"]),
        ("b", "c", ["d", "e"]),
        ("c", "d", ["e"]),  # What was known already still holds.
        ("d", "e", []),
        ("d", "e", ["f"]),
    ]


def snapshot(state):
    return knob_snapshot(
        version=1, state=state, base_url="http://bridge.example:8090", spotify_configured=True, art_options=ArtOptions(size=360)
    )


def test_the_state_message_only_grows_at_its_end():
    state = line("a", "b", "c", "d", "e")
    state.upcoming[0] |= {"title": "RAIN - AO VIVO", "artists": ["THE LOUD BAND"]}
    full, plain = snapshot(state), snapshot(line("a", "b"))
    assert list(full)[-1] == list(snapshot(None))[-1] == "upcoming"
    assert (plain["upcoming"], snapshot(None)["upcoming"]) == ([], [])
    assert ids(full["upcoming"]) == ["c", "d", "e"]
    assert full["upcoming"][1].keys() == full["next_track"].keys() - {"art"}
    assert full["upcoming"][0]["display_title"] and full["upcoming"][0]["display_artist"]
    assert "display_title" not in full["upcoming"][1]
    changing = ("upcoming", "server", "payload_hash", "playback_hash")
    assert {k: v for k, v in full.items() if k not in changing} == {k: v for k, v in plain.items() if k not in changing}
    assert full["playback_hash"] != plain["playback_hash"]
    assert len(json.dumps(full["upcoming"])) < 1_500


def test_another_upcoming_song_is_a_change():
    assert states_are_meaningfully_different(line("a", "b", "c"), line("a", "b", "d"), progress_drift_ms=5000)


def test_the_scene_has_the_pictures_in_the_same_order(monkeypatch):
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", True)
    monkeypatch.setattr(runtime.cover_pictures, "state_of", lambda image_id: "ready" if image_id == image("c") else "preparing")
    state = line("a", "b", "c", "d", "e")
    state.upcoming[1] |= {"album_art_id": None}
    payload = scene.scene_payload(state, version=1)
    assert payload["upcoming"] == [
        {"image_id": image("c"), "path": f"/v1/knob/pictures/{image('c')}.json", "state": "ready"},
        None,
        {"image_id": image("e"), "path": f"/v1/knob/pictures/{image('e')}.json", "state": "preparing"},
    ]
    assert set(payload["pictures"]) == {"current", "next", "previous"}
    assert list(payload)[-4:] == ["upcoming", "version", "updated_at_ms", "hash"]
    assert scene.scene_payload(None, version=1)["upcoming"] == []
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", False)
    assert scene.scene_payload(state, version=1)["upcoming"] == []


async def test_the_scene_is_sent_when_an_upcoming_picture_is_ready(monkeypatch):
    sent = []

    async def publish(key, *_args, **_options):
        sent.append(key)

    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", publish)
    monkeypatch.setattr(runtime.broker, "current_state", line("a", "b", "c"))
    await scene.pictures_changed(image("c"))
    assert sent == ["scene"]


# -- Pictures


def covers(current, following, previous, *upcoming):
    state = pictured(current, following, previous)
    state.upcoming = [{"album_art_id": name, "album_art_url": f"https://i.scdn.co/image/{name}"} for name in upcoming]
    return state


def fetched(bench):
    return [url[-40:] for url in bench.fetched]


async def test_upcoming_covers_come_last_and_the_same_cover_only_once(tmp_path):
    bench = Bench(tmp_path)
    bench.pictures.prepare(covers(ONE, TWO, THREE, TWO, FOUR, FIVE))
    await ahead(bench)
    assert fetched(bench) == [ONE, TWO, THREE, FOUR, FIVE]
    # One step on: only the song that is new at the end costs work.
    bench.pictures.prepare(covers(TWO, FOUR, ONE, FIVE, SIX))
    await ahead(bench)
    assert fetched(bench)[5:] == [SIX]


async def test_an_upcoming_cover_never_delays_the_current_one(tmp_path):
    bench = Bench(tmp_path)
    bench.pictures.prepare(covers(ONE, TWO, None, THREE, FOUR))
    await until(lambda: bench.made == 3)  # THREE is being drawn.
    bench.slow = asyncio.Event()
    bench.pictures.prepare(covers(FIVE, SIX, None, SEVEN))
    assert await asyncio.wait_for(bench.pictures.picture(FIVE, "full"), 2)
    bench.slow.set()
    await ahead(bench)
    assert fetched(bench) == [ONE, TWO, THREE, FIVE, SIX, SEVEN]  # Nobody makes THREE and FOUR any more.


# -- The way back and the editions


async def test_songs_that_were_skipped_quickly_are_the_way_back():
    broker = ConnectionBroker(Settings(_env_file=None))
    await broker.publish_if_changed(line("a", "b", "c", "d", "e"))
    await broker.publish_if_changed(line("d", "e", "f"))
    assert broker.current_state.previous_track["id"] == "c"
    assert broker.current_state.previous_track["context_uri"] == "spotify:playlist:one"
    assert broker._history._past[-3]["id"] == "a"
    await broker.publish_if_changed(line("c", "d", "e"))
    assert broker.current_state.previous_track["id"] == "b"
    assert state_covers(broker.current_state)["previous"][0] == image("b")


async def test_a_song_that_played_before_is_no_skip_although_it_is_upcoming_again():
    broker = ConnectionBroker(Settings(_env_file=None))
    await broker.publish_if_changed(line("a", "b", "c"))
    await broker.publish_if_changed(line("b", "c", "a"))
    await broker.publish_if_changed(line("a", "b", "c"))  # Back, from another app.
    assert broker.current_state.previous_track is None


async def test_editions_of_upcoming_songs_are_used_but_never_asked_for():
    broker = ConnectionBroker(Settings(_env_file=None))
    asked = []

    async def lookup(track_id):
        asked.append(track_id)
        return None

    broker.set_edition_lookup(lookup, allowed=lambda: True)
    broker.editions.learn("c", previews("other")[0])
    await broker.publish_if_changed(line("a", "b", "c", "d"))
    await asyncio.gather(*broker._background_tasks)
    assert ids(broker.current_state.upcoming) == ["other", "d"]
    assert asked == ["b"]


async def test_an_edition_is_learned_also_after_a_skip():
    broker = ConnectionBroker(Settings(_env_file=None))
    await broker.publish_if_changed(line("a", "b", "c"))
    plays = song("new")
    plays.title = "Song c"
    await broker.publish_if_changed(plays)
    assert broker.editions.resolve(previews("c")[0])["id"] == "new"
