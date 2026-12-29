"""Every command goes to the speaker that plays, whatever speaker was chosen before and whatever became of it."""

import httpx
import pytest

from app import command_flow, routes_playback, runtime
from app.errors import DEVICE_GONE, NOT_ALLOWED
from app.knob_state import mqtt_status_payload
from app.models import PlaybackCommand, SeekCommand, VolumeCommand
from app.store import TargetDevice
from slow_spotify import DEVICE, Bridge, SlowSpotify

PLAYER, DEVICES = "/me/player", "/me/player/devices"
PHONE = {"id": "phone", "name": "Phone", "type": "Smartphone", "is_active": False, "is_restricted": False,
         "volume_percent": 100, "supports_volume": False}
COMMANDS = {
    "next": ({}, "/me/player/next"),
    "previous": ({}, "/me/player/previous"),
    "play": ({}, "/me/player/play"),
    "pause": ({}, "/me/player/pause"),
    "play_pause": ({}, "/me/player/pause"),
    "seek": ({"position_ms": 1000}, "/me/player/seek"),
    "volume_set": ({"volume_percent": 54}, "/me/player/volume"),
    "shuffle_set": ({"enabled": True}, "/me/player/shuffle"),
    "repeat_set": ({"mode": "track"}, "/me/player/repeat"),
    "select_source": ({"uri": "spotify:playlist:p"}, "/me/player/play"),
    "play_library_item": ({"item_uri": "spotify:track:a", "context_uri": "spotify:playlist:p"}, "/me/player/play"),
}
every_command = pytest.mark.parametrize("command", COMMANDS)
# What became of the stored speaker since the music left it.
STORED = {
    "gone from the list": (TargetDevice(device_id="phone", device_name="Phone"), [DEVICE]),
    "listed and silent": (TargetDevice(device_id="phone", device_name="Phone"), [PHONE, DEVICE]),
    "restricted": (TargetDevice(device_id="phone"), [PHONE | {"is_restricted": True}, DEVICE]),
    "without an id": (TargetDevice(device_name="Old name"), [DEVICE]),
    "never chosen": (None, [DEVICE]),
    "an empty list": (TargetDevice(device_id="phone"), []),
}


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    # This small Spotify does not show every change, and here only the way of the command counts.
    monkeypatch.setattr(command_flow, "LAST_LOOKS", ())
    monkeypatch.setattr(command_flow, "command_follow_up_delays", lambda *_: ())
    bridge.listed, bridge.stored, bridge.player_is_gone = [DEVICE], TargetDevice(device_id="phone", device_name="Phone"), False
    act = bridge.spotify.act
    changes = {path for _, path in COMMANDS.values()}

    def answer(path, request):
        named = request.url.params.get("device_id")
        if path == DEVICES:
            return httpx.Response(200, json={"devices": bridge.listed})
        if path in changes and bridge.player_is_gone and named is None:
            return httpx.Response(404, json={"error": {"status": 404, "message": "No active device found", "reason": "NO_ACTIVE_DEVICE"}})
        if path in changes and named == "phone" and "volume" in path:
            return httpx.Response(403, json={"error": {"status": 403, "reason": "VOLUME_CONTROL_DISALLOW"}})
        return act(path, request)

    def store(target):
        bridge.stored = target

    monkeypatch.setattr(bridge.spotify, "act", answer)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: bridge.stored)
    monkeypatch.setattr(runtime.store, "set_target_device", store)
    await bridge.start()
    return bridge


def sent(made, command):
    """The speakers that the requests of this command named."""
    return [params.get("device_id") for _, path, params in made.spotify.asked if path == COMMANDS[command][1]]


async def press(made, command, **more):
    await made.press((command, COMMANDS[command][0] | more))
    return made.results()[-1]


def was_refused(result):
    """By anybody. That this small Spotify does not show a change afterwards is another matter."""
    return "error_envelope" in result and result["error_envelope"]["code"] in (DEVICE_GONE, NOT_ALLOWED)


@every_command
@pytest.mark.parametrize("stored", STORED)
async def test_the_speaker_that_plays_gets_it(made, command, stored):
    made.stored, made.listed = STORED[stored]
    result = await press(made, command)
    assert not was_refused(result)
    assert sent(made, command) == [None]
    assert DEVICES not in made.spotify.paths()[:1]  # No question before it.


@every_command
@pytest.mark.parametrize("volume", [{"volume_percent": 0}, {"volume_percent": None, "supports_volume": False}])
async def test_a_silent_speaker_or_a_phone_that_plays_takes_it(made, command, volume):
    speaker = DEVICE | volume
    made.listed, made.stored = [speaker], TargetDevice(device_id=speaker["id"])
    assert not was_refused(await press(made, command))
    assert sent(made, command) == [None]


@every_command
async def test_an_old_or_wrong_look_does_not_refuse(made, command):
    made.broker.last_playback_check_monotonic = float("-inf")
    made.broker.current_state = made.broker.current_state.model_copy(update={"device_id": "phone", "device_is_active": False})
    assert not was_refused(await press(made, command))
    assert sent(made, command) == [None]


@every_command
async def test_a_speaker_that_only_the_new_list_shows(made, command):
    made.player_is_gone = True
    assert not was_refused(await press(made, command))
    assert sent(made, command) == [None, DEVICE["id"]]
    assert made.stored.device_id == DEVICE["id"]


@pytest.mark.parametrize("command", [name for name in COMMANDS if name != "volume_set"])
async def test_nothing_starts_in_another_room_when_nothing_plays(made, command):
    made.player_is_gone, made.listed = True, [PHONE, DEVICE | {"is_active": False}]
    result = await press(made, command)
    assert (result["ok"], result["error_envelope"]["code"]) == (False, DEVICE_GONE)
    assert sent(made, command) == [None]


@pytest.mark.parametrize(("stored", "named"), [("speaker", [None, "speaker"]), ("gone", [None])])
async def test_the_volume_of_a_silent_speaker(made, stored, named):
    made.player_is_gone, made.listed, made.stored = True, [DEVICE | {"is_active": False}], TargetDevice(device_id=stored)
    await press(made, "volume_set")
    assert sent(made, "volume_set") == named


@every_command
async def test_a_named_speaker_is_kept(made, command):
    await press(made, command, device_id="phone")
    assert sent(made, command) == ["phone"]


async def test_skips_in_a_row(made):
    await made.press("next", "next", "previous", "next")
    assert [result["ok"] for result in made.results()] == [True] * 4
    assert (sent(made, "next"), sent(made, "previous")) == ([None] * 3, [None])


@pytest.mark.parametrize(
    ("command", "call"),
    [
        ("play", lambda client: routes_playback.play(PlaybackCommand(), client)),
        ("pause", lambda client: routes_playback.pause(None, client)),
        ("next", lambda client: routes_playback.next_track(None, client)),
        ("previous", lambda client: routes_playback.previous_track(None, client)),
        ("seek", lambda client: routes_playback.seek(SeekCommand(position_ms=1000), client)),
        ("volume_set", lambda client: routes_playback.set_volume(VolumeCommand(volume_percent=54), client)),
    ],
)
async def test_rest_does_the_same(made, command, call):
    await call(made.client)
    assert sent(made, command) == [None]


@pytest.mark.parametrize("stored", ["gone from the list", "listed and silent", "restricted", "without an id", "an empty list"])
async def test_the_status_is_ready_while_music_plays(made, monkeypatch, stored):
    made.stored, listed = STORED[stored]
    monkeypatch.setattr("app.device_targets.cached_devices", listed)
    assert mqtt_status_payload()["status"] == "ready"
