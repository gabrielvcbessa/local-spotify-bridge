"""Nothing plays: the knob offers the last playlist in its room, and one command starts it."""

import json

import pytest

from app import command_flow, device_targets, library_payloads, runtime, scene
from app.broker import ConnectionBroker
from app.config import Settings
from app.errors import error_code_for_exception
from test_play_on_device import FakeSpotify, bridge, playing, refusal  # noqa: F401


LAST = "spotify:playlist:last"
FIRST_SONG = {"context_uri": LAST, "offset": {"position": 0}, "position_ms": 0}


@pytest.fixture
def start(bridge, monkeypatch):  # noqa: F811
    """What Spotify still holds, and then the state after the start."""

    def install(held, *states, **options):
        client, targets = bridge(FakeSpotify(states or [playing("office", LAST)], player=(held,), **options))
        library_payloads.read_playlists.items = [{"uri": "spotify:playlist:x", "name": "X"}, {"uri": LAST, "name": "NOITE LOUCA"}]
        library_payloads.playlist_uris[:] = [LAST, "spotify:playlist:x"]
        monkeypatch.setattr(device_targets, "cached_devices", client.device_items)
        monkeypatch.setattr(runtime.broker, "current_state", None)
        runtime.recent_playlists.observe(playing("office", LAST).model_copy(update={"device_name": "Office"}))
        return client, targets

    return install


def paused(device_id, uri=LAST):
    return playing(device_id, uri, item="held", is_playing=False, progress_ms=42_000)


def press(**fields):
    return command_flow.handle_mqtt_command({"type": "play_last", "request_id": "r"} | fields)


def plays(client):
    return [call for call in client.calls if call[0] == "play"]


async def test_the_scene_names_playlist_and_room_only_without_music(start):
    start(None)
    offer = scene.scene_payload(None, version=1)
    assert offer["last"] == {
        "playlist": {"uri": LAST, "name": "NOITE LOUCA", "index": 0, "display_name": "Noite Louca"},
        "room": {"id": "office", "name": "Office", "bedroom": False, "display_name": "Office"},
    }
    assert len(json.dumps(offer)) < 2000
    assert scene.scene_payload(paused("office"), version=1)["last"] == offer["last"]
    assert scene.scene_payload(playing("office", LAST), version=1)["last"] is None


async def test_nothing_is_offered_when_playlist_or_room_is_gone(start, monkeypatch):
    client, _ = start(None)
    items = library_payloads.read_playlists.items
    library_payloads.read_playlists.items = items[:1]
    assert scene.last_played() is None
    library_payloads.read_playlists.items = items
    for devices in (None, [], client.device_items[:1], [{"id": "office", "name": "Office", "is_restricted": True}], [{"id": None, "name": "Office"}]):
        monkeypatch.setattr(device_targets, "cached_devices", devices)
        assert scene.last_played() is None
    monkeypatch.setattr(device_targets, "cached_devices", [{"id": "new", "name": "office"}])
    assert scene.last_played()["room"]["id"] == "new"


async def test_nothing_is_offered_before_anything_played(start, monkeypatch, tmp_path):
    from app.recent_playlists import RecentPlaylists

    client, _ = start(None)
    monkeypatch.setattr(runtime, "recent_playlists", RecentPlaylists(Settings(DATA_PATH=str(tmp_path / "new" / "s"), _env_file=None)))
    assert scene.last_played() is None
    with pytest.raises(Exception, match="not in the library"):
        await press()
    assert client.calls == []


@pytest.mark.parametrize(
    "held, body",
    [
        (None, FIRST_SONG),
        (paused("office"), {}),
        (paused("kitchen"), {"context_uri": LAST, "offset": {"uri": "spotify:track:held"}, "position_ms": 42_000}),
        (paused("office", "spotify:playlist:x"), FIRST_SONG),
        (paused("office", None), FIRST_SONG),
    ],
)
async def test_it_goes_on_where_spotify_stopped_or_from_the_beginning(start, held, body):
    client, targets = start(held)
    result = await press(uri=LAST, device_id="office")
    assert client.calls == [("play", body, "office")]
    assert (result["ok"], result["confirmation_reason"], result["expected_playing"]) == (True, "context_matches", True)
    assert [target.device_id for target in targets] == ["office"]


async def test_a_place_that_is_gone_starts_from_the_beginning(start):
    client, _ = start(paused("kitchen"), refusals=[refusal(404, "Track not in context")])
    assert (await press())["ok"] is True
    assert plays(client)[-1] == ("play", FIRST_SONG, "office")
    assert len(plays(client)) == 2


async def test_music_that_started_meanwhile_is_not_replaced(start):
    client, _ = start(paused("office"), refusals=[refusal(403, "Restriction violated")])
    client.player = [paused("office"), playing("phone", "spotify:playlist:x")]
    with pytest.raises(Exception) as caught:
        await press()
    assert plays(client) == [("play", {}, "office")]
    assert error_code_for_exception(caught.value) == "not_allowed"


async def test_a_sleeping_speaker_is_woken_and_goes_on(start):
    client, _ = start(paused("office"), refusals=[refusal(404)])
    assert (await press())["ok"] is True
    assert client.calls == [("play", {}, "office"), ("transfer", "office", False), ("play", {}, "office")]


@pytest.mark.parametrize("status", [429, 404])
async def test_a_busy_spotify_or_dead_room_is_not_asked_again_and_again(start, status):
    client, _ = start(paused("office"), refusals=[refusal(status)] * 9)
    with pytest.raises(Exception):
        await press()
    assert all(body == {} for _, body, _ in plays(client))


@pytest.mark.parametrize(
    "held, fields, options, code",
    [
        (playing("kitchen", "spotify:playlist:x"), {}, {}, "not_allowed"),
        (None, {"uri": "spotify:playlist:x"}, {}, "failed"),
        (None, {"device_id": "kitchen"}, {}, "failed"),
        (None, {}, {"playback_state": [refusal(500)]}, "spotify_busy"),
    ],
)
async def test_nothing_starts_when_it_is_not_what_the_knob_showed(start, held, fields, options, code):
    client, _ = start(held, **options)
    with pytest.raises(Exception) as caught:
        await press(**fields)
    assert (client.calls, error_code_for_exception(caught.value)) == ([], code)


@pytest.mark.parametrize("gone, code", [("room", "device_gone"), ("playlist", "failed"), ("restricted", "not_allowed")])
async def test_nothing_starts_when_playlist_or_room_is_gone(start, monkeypatch, gone, code):
    client, _ = start(None)
    if gone == "room":
        client.device_items = client.device_items[:1]
    elif gone == "playlist":
        library_payloads.read_playlists.items = []
    else:
        client.device_items = [{"id": "office", "name": "Office", "is_restricted": True}]
    with pytest.raises(Exception) as caught:
        await press()
    assert (client.calls, error_code_for_exception(caught.value)) == ([], code)


def test_the_early_answer_is_for_this_command_too():
    broker = ConnectionBroker(Settings(_env_file=None))
    assert broker._understands_early_answer('{"type": "play_last"}')
    assert not broker._understands_early_answer('{"type": "play"}')


@pytest.mark.parametrize("command, call, saved", [("save_current_track", "save", True), ("unsave_current_track", "unsave", False)])
@pytest.mark.parametrize("fields", [{"track_uri": "spotify:track:t9"}, {"track_id": "t9"}, {}])
async def test_like_and_unlike_are_the_same_over_mqtt(start, monkeypatch, command, call, saved, fields):
    """Through the broker, as a message on the command topic."""
    after = playing("office", LAST, item="t9").model_copy(update={"item_saved": saved})
    client, _ = start(None, after)
    calls, results = [], []

    async def save(track_id):
        calls.append(("save", track_id))

    async def unsave(track_id):
        calls.append(("unsave", track_id))

    client.save_track, client.remove_saved_track = save, unsave
    broker = runtime.broker

    async def respond(_topic, response):
        results.append(response)

    monkeypatch.setattr(broker, "current_state", after.model_copy(update={"item_saved": not saved}))
    monkeypatch.setattr(broker, "_mqtt_command_handler", command_flow.handle_mqtt_command)
    monkeypatch.setattr(broker, "_publish_mqtt_rpc_response", respond)
    await broker._handle_mqtt_message(broker.mqtt_topic("command"), json.dumps({"type": command, "request_id": f"{command}{fields}"} | fields))
    assert calls == [(call, "t9")]
    assert (results[0]["ok"], results[0]["track_saved"], results[0]["confirmation_reason"]) == (True, saved, "saved_state_matches")
