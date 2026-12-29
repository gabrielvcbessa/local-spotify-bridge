"""The volume belongs to the speaker that plays, also when another one was chosen before."""

import httpx
import pytest

from app import device_targets, routes_playback, runtime
from app.models import VolumeCommand
from app.store import TargetDevice
from slow_spotify import DEVICE, Bridge, SlowSpotify

VOLUME, DEVICES = "/me/player/volume", "/me/player/devices"
PHONE = {"id": "phone", "name": "Phone", "type": "Smartphone", "is_active": False, "is_restricted": False,
         "volume_percent": 100, "supports_volume": False}


@pytest.fixture
async def made(monkeypatch):
    """The music plays on the speaker, and the phone is the stored one."""
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    listed = [PHONE, DEVICE]
    act = bridge.spotify.act

    def with_phone(path, request):
        if path == DEVICES:
            return httpx.Response(200, json={"devices": listed})
        if path == VOLUME and request.url.params.get("device_id") == "phone":
            return httpx.Response(403, json={"error": {"status": 403, "reason": "VOLUME_CONTROL_DISALLOW"}})
        return act(path, request)

    monkeypatch.setattr(bridge.spotify, "act", with_phone)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="phone", device_name="Phone"))
    bridge.listed = listed
    await bridge.start()
    return bridge


def sent_to(made):
    return [params.get("device_id") for _, path, params in made.spotify.asked if path == VOLUME]


async def test_the_speaker_that_plays_gets_the_volume(made):
    await made.press(("volume_set", {"volume_percent": 54}))
    assert made.results()[-1]["ok"] is True
    assert (made.spotify.volume, sent_to(made)) == (54, [None])
    assert DEVICES not in made.spotify.paths()  # No detour.


async def test_also_when_the_last_look_is_old(made):
    made.broker.last_playback_check_monotonic = float("-inf")
    await made.press(("volume_set", {"volume_percent": 54}))
    assert made.results()[-1]["ok"] is True
    assert (made.spotify.volume, sent_to(made)) == (54, [None])


async def test_a_named_speaker_is_kept(made):
    await made.press(("volume_set", {"volume_percent": 54, "device_id": "phone"}))
    assert (made.results()[-1]["ok"], sent_to(made)) == (False, ["phone"])


async def test_rest_does_the_same(made):
    await routes_playback.set_volume(VolumeCommand(volume_percent=54), made.client)
    assert (made.spotify.volume, sent_to(made)) == (54, [None])


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (TargetDevice(device_id="phone"), "phone"),
        (TargetDevice(device_id="gone", device_name="phone"), "phone"),
        (TargetDevice(device_name="phone"), "phone"),
        (TargetDevice(device_id="gone"), None),
        (None, None),
    ],
)
async def test_the_stored_one_counts_when_nothing_plays(made, monkeypatch, stored, expected):
    made.listed[:] = [PHONE]
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: stored)
    assert await device_targets.volume_device_id(made.client, None) == expected
