"""The command `transfer`: at once when the list of speakers is recent."""

import time

import httpx
import pytest

from app import device_targets
from slow_spotify import DEVICE, Bridge, SlowSpotify

OTHER = DEVICE | {"id": "other", "name": "Other", "is_active": False}


@pytest.fixture
async def made(monkeypatch):
    spotify = SlowSpotify(latency=0.0)
    spotify.devices, spotify.refusals = [DEVICE, OTHER], []
    real = spotify.act

    def act(path, request):
        if path == "/me/player" and request.method == "PUT":
            if spotify.refusals:
                return httpx.Response(spotify.refusals.pop(0), json={})
            spotify.moved = True
            return httpx.Response(204)
        if path == "/me/player/devices":
            return httpx.Response(200, json={"devices": spotify.devices})
        answer = real(path, request)
        if path == "/me/player" and getattr(spotify, "moved", False):
            answer = httpx.Response(200, json=answer.json() | {"device": OTHER | {"is_active": True}})
        return answer

    spotify.act = act
    bridge = Bridge(monkeypatch, spotify)
    monkeypatch.setattr(device_targets, "cached_devices", list(spotify.devices))
    monkeypatch.setattr(device_targets, "cached_devices_at", time.monotonic())
    await bridge.start()
    return bridge


async def move(made, to="other"):
    await made.press(("transfer", {"device_id": to, "play": True}))
    return made.results()[-1], made.spotify.paths()


async def test_a_recent_list_needs_no_question_first(made):
    result, paths = await move(made)
    assert (result["ok"], paths[0]) == (True, "/me/player")
    assert paths.count("/me/player/devices") == 1  # The one after the move, as always.


@pytest.mark.parametrize("why", ["old", "unknown", "restricted"])
async def test_otherwise_the_list_is_asked_for_first(made, monkeypatch, why):
    if why == "old":
        monkeypatch.setattr(device_targets, "cached_devices_at", time.monotonic() - 61)
    else:
        known = [DEVICE] if why == "unknown" else [DEVICE, OTHER | {"is_restricted": True}]
        monkeypatch.setattr(device_targets, "cached_devices", known)
    result, paths = await move(made)
    assert (result["ok"], paths[:2]) == (True, ["/me/player/devices", "/me/player"])


async def test_a_speaker_that_is_gone_meanwhile_is_told(made):
    made.spotify.refusals, made.spotify.devices = [404], [DEVICE]
    result, paths = await move(made)
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "device_gone")
    assert paths == ["/me/player", "/me/player/devices"]


async def test_after_a_wrong_refusal_it_moves_once_more(made):
    made.spotify.refusals = [404]
    result, paths = await move(made)
    assert result["ok"] is True
    assert paths[:3] == ["/me/player", "/me/player/devices", "/me/player"]


async def test_another_refusal_is_not_repeated(made):
    made.spotify.refusals = [403]
    result, paths = await move(made)
    assert (result["error_envelope"]["code"], paths) == ("not_allowed", ["/me/player"])
