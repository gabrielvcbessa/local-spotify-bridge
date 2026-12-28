"""A speaker took the volume, and Spotify names the old one for longer than the command looks."""

import asyncio
import time

import httpx
import pytest

from app import background, command_flow, knob_state
from app.broker import StatePoller
from app.late_volume import HOLD_SECONDS, SEEN_SECONDS
from slow_spotify import DEVICE, Bridge, SlowSpotify

VOLUME, PLAYER = "/me/player/volume", "/me/player"


class Clock:
    """The real time, and what a test adds to it."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self):
        return time.monotonic() + self.ahead


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    bridge.spotify.volume = 48
    bridge.clock = Clock()
    monkeypatch.setattr(bridge.broker, "_clock", bridge.clock)
    bridge.poller = StatePoller(lambda: knob_state.regular_look(bridge.client), bridge.broker, 5)
    await bridge.start()
    return bridge


def late(made, volume=48):
    """The player keeps this value, whatever is set."""
    made.spotify.older["volume"] = volume


async def turn(made, percent, **fields):
    await made.press(("volume_set", {"volume_percent": percent} | fields))
    result = made.results()[-1]
    return result["ok"], result["confirmation_reason"]


async def poll(made, seconds=0.0):
    made.clock.ahead += seconds
    await made.poller.poll_once()
    return made.broker.current_state.device_volume_percent


async def test_the_case_that_was_seen(made):
    """Accepted, and the old 48 in every look for four seconds. Minutes later it was 50."""
    late(made)
    started = time.monotonic()
    assert await turn(made, 50) == (True, "accepted_not_seen_yet")
    assert time.monotonic() - started < 2.7  # Not longer than before.
    result = made.results()[-1]
    assert (result["state_confirmed"], result["phase"], "error" in result) == (True, "confirmed", False)
    assert made.spotify.paths().count(PLAYER) >= 4
    for seconds in (0.3, 1.3, 5.0, 10.0):
        assert await poll(made, seconds) == 50
    made.spotify.older.clear()
    assert await poll(made, 60.0) == 50
    assert made.shown("volume_percent") == [50]  # Never the old one in between.
    assert len(made.results()) == 1


async def test_a_change_that_never_happened_is_shown_at_the_end_without_an_error(made):
    late(made)
    await turn(made, 50)
    assert await poll(made, HOLD_SECONDS - 5) == 50
    assert await poll(made, 5) == 48
    assert made.shown("volume_percent") == [50, 48]
    assert len(made.results()) == 1


async def test_one_look_comes_at_the_end_of_the_hold(made, monkeypatch):
    looks = []
    monkeypatch.setattr(background.poller, "request_immediate_check", lambda: looks.append(1))
    late(made)
    await turn(made, 50)
    assert looks == [1]
    made.spotify.older.clear()
    await turn(made, 60)
    assert looks == [1]  # Seen, so nothing is open.

    monkeypatch.setattr(command_flow, "HOLD_SECONDS", 0.2)
    late(made, 60)
    press = asyncio.ensure_future(turn(made, 70))
    while not made.results()[2:]:
        await asyncio.sleep(0.02)
    made.spotify.older.clear()
    await poll(made)
    await press
    assert looks == [1]


async def test_a_third_value_counts_at_once(made):
    late(made)
    await turn(made, 50)
    late(made, 20)
    assert await poll(made) == 20
    late(made)
    assert await poll(made) == 48  # And nothing is held any more.


async def test_a_third_value_during_the_command_is_still_a_failure(made):
    late(made, 20)
    assert await turn(made, 50) == (False, "volume_mismatch")
    assert made.shown("volume_percent") == [20]


async def test_another_speaker_counts_at_once(made):
    late(made)
    await turn(made, 50)
    real = made.spotify.act

    def act(path, request):
        answer = real(path, request)
        if path == PLAYER:
            return httpx.Response(200, json=answer.json() | {"device": DEVICE | {"id": "other", "volume_percent": 48}})
        return answer

    made.spotify.act = act
    assert await poll(made) == 48


async def test_a_volume_for_another_speaker_than_the_playing_one_is_not_called_accepted(made):
    late(made)
    other = DEVICE | {"id": "other", "is_active": False}
    real = made.spotify.act

    def act(path, request):
        return httpx.Response(200, json={"devices": [DEVICE, other]}) if path == "/me/player/devices" else real(path, request)

    made.spotify.act = act
    assert (await turn(made, 50, device_id="other"))[0] is False
    assert await poll(made) == 48


async def test_a_second_command_replaces_the_first(made):
    late(made)
    await turn(made, 50)
    assert await turn(made, 60) == (True, "accepted_not_seen_yet")
    late(made, 50)  # The first one shows late. It is on the way to 60.
    assert await poll(made) == 60
    late(made)
    assert await poll(made) == 60
    assert await poll(made, HOLD_SECONDS) == 48
    assert made.shown("volume_percent") == [50, 60, 48]


async def test_the_first_volume_is_no_proof_of_the_second(made):
    """51 is near 52, but it is only the late answer to the command before."""
    late(made)
    await turn(made, 51)
    late(made, 51)
    assert await turn(made, 52) == (True, "accepted_not_seen_yet")
    assert made.broker.current_state.device_volume_percent == 52


async def test_back_to_the_volume_from_before(made):
    late(made)
    await turn(made, 60)
    assert await turn(made, 48) == (True, "volume_matches")
    late(made, 60)
    assert await poll(made, SEEN_SECONDS + 5) == 48  # The 60 in between comes late.


async def test_a_second_command_after_the_end_of_the_hold_knows_the_real_volume(made):
    late(made)
    await turn(made, 50)
    made.clock.ahead += HOLD_SECONDS + 10
    assert await turn(made, 60) == (True, "accepted_not_seen_yet")
    assert made.shown("volume_percent") == [50, 60]


async def test_a_refused_second_command_leaves_the_first(made):
    late(made)
    await turn(made, 50)
    made.spotify.failures[VOLUME] = [403]
    await made.press(("volume_set", {"volume_percent": 60}))
    assert made.results()[-1]["error_envelope"]["code"] == "not_allowed"
    assert await poll(made) == 50


async def test_a_speaker_that_rounds(made):
    late(made, 46)
    assert await turn(made, 45) == (True, "volume_matches")
    assert await poll(made) == 46  # The truth, not what was asked.
    late(made, 48)
    assert await poll(made, SEEN_SECONDS) == 48


async def test_three_away_is_not_rounded(made):
    late(made, 43)
    assert await turn(made, 40) == (False, "volume_mismatch")


async def test_the_old_volume_is_not_a_rounded_one(made):
    late(made)
    assert await turn(made, 47) == (True, "accepted_not_seen_yet")
    assert await poll(made, HOLD_SECONDS) == 48


async def test_an_old_answer_after_the_new_volume_does_not_count(made):
    assert await turn(made, 50) == (True, "volume_matches")
    late(made)
    assert await poll(made, SEEN_SECONDS - 1) == 50
    assert await poll(made, 1.5) == 48


async def test_a_volume_from_elsewhere_through_the_bridge_ends_the_hold(made):
    late(made)
    await turn(made, 50)
    made.broker.forget_settled()  # Every REST command does this.
    assert await poll(made) == 48


async def test_a_pause_that_stays_unseen_is_still_a_failure(made):
    made.spotify.older["is_playing"] = True
    await made.press("pause")
    assert made.results()[-1]["confirmation_reason"] == "playing_state_mismatch"
