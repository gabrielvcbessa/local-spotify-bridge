"""When Spotify asks for a pause, a press that would come too late is refused at once."""

import asyncio
import time

import httpx
import pytest

from app.spotify import SpotifyPaused, patience
from slow_spotify import Bridge, SlowSpotify

PLAYER, VOLUME, PAUSE, NEXT = "/me/player", "/me/player/volume", "/me/player/pause", "/me/player/next"


def pause(made, group, seconds):
    made.client._rate_limiter_for(group).record_response(429, str(seconds))


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify())
    await bridge.start()
    return bridge


@pytest.mark.parametrize("command", [("volume_set", {"volume_percent": 40}), "pause", "play", "play_pause", "next", "previous"])
async def test_a_command_that_would_run_late_is_refused_at_once(made, command):
    pause(made, "commands", 8)
    started = time.monotonic()
    await made.press(command)
    assert time.monotonic() - started < 0.5
    result = made.results()[-1]
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "spotify_busy")
    assert not [path for path in made.spotify.paths() if path.startswith(PLAYER + "/")]
    assert made.broker.state_held is False


async def test_presses_after_a_429_are_not_carried_out_later(made):
    real = made.spotify.act

    def busy_once(path, request):
        if path == PAUSE and made.spotify.paths().count(PAUSE) == 1:
            return httpx.Response(429, headers={"Retry-After": "8"}, json={})
        return real(path, request)

    made.spotify.act = busy_once
    await made.press("pause", "pause", ("volume_set", {"volume_percent": 50}), gap=0.05)
    assert [result["error_envelope"]["code"] for result in made.results()] == ["spotify_busy"] * 3
    assert made.spotify.paths().count(PAUSE) == 1
    assert VOLUME not in made.spotify.paths()


async def test_a_short_pause_is_waited_for(made):
    pause(made, "commands", -0.2)  # With the half second on top, a moment is left.
    await made.press("pause")
    assert made.results()[-1]["ok"] is True


async def test_the_device_list_does_not_hold_a_command_back(made):
    made.broker.last_playback_check_monotonic -= 60
    pause(made, "devices", 8)
    await made.press("pause")
    assert made.results()[-1]["ok"] is True


async def test_nor_when_the_speaker_has_to_be_looked_for(made):
    pause(made, "devices", 8)
    made.spotify.failures["/me/player/pause"] = [404]
    await made.press("pause")
    assert made.results()[-1]["error_envelope"]["code"] == "spotify_busy"
    assert made.spotify.paths() == ["/me/player/pause"]


@pytest.mark.parametrize(
    ("command", "field", "value"),
    [(("volume_set", {"volume_percent": 40}), "volume_percent", 40), ("pause", "playing", False)],
)
async def test_accepted_but_not_to_be_seen_shows_what_was_accepted(made, command, field, value):
    pause(made, "playback", 8)
    started = time.monotonic()
    await made.press(command)
    assert time.monotonic() - started < 0.5
    result = made.results()[-1]
    assert (result["ok"], result["state_confirmed"], result["confirmation_reason"]) == (True, True, "accepted_by_spotify")
    assert made.shown(field) == [value]


@pytest.mark.parametrize("display", [True, False])
async def test_a_skip_that_cannot_be_checked_is_no_failure(monkeypatch, display):
    made = Bridge(monkeypatch, SlowSpotify(), display=display)
    await made.start()
    pause(made, "playback", 8)
    await made.press("next")
    assert made.spotify.paths() == [NEXT]
    assert [(result["ok"], result["phase"]) for result in made.results()] == [(True, "accepted")]
    assert made.broker.state_held is False


async def test_only_commands_are_in_a_hurry(made):
    pause(made, "commands", 8)
    with patience(2.0):
        with pytest.raises(SpotifyPaused):
            await made.client.pause()
        with patience(None), pytest.raises(TimeoutError):  # The way back to the old music may wait.
            async with asyncio.timeout(0.05):
                await made.client.pause()


async def test_a_poll_still_waits(made):
    pause(made, "playback", 0)
    asked = asyncio.ensure_future(made.client.playback_state())
    await asyncio.sleep(0.1)
    assert not asked.done()
    assert (await asked).item_id == "a"
