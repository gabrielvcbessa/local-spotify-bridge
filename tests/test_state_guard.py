"""A look at the player that is older than a command must not bring the old state back."""

import asyncio
import time

import pytest

from app import broker, command_flow, knob_state, routes_library, routes_playback, runtime
from app.broker import StatePoller
from slow_spotify import Bridge, SlowSpotify

PLAYER, NEXT = "/me/player", "/me/player/next"
LOUDER = ("volume_set", {"volume_percent": 40})


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify())
    await bridge.start()
    bridge.poller = StatePoller(bridge.client.current_playback, bridge.broker, 5)
    return bridge


async def test_a_poll_from_before_a_volume_command_is_dropped(made):
    made.spotify.held_back[PLAYER] = [0.4]
    poll = asyncio.ensure_future(made.poller.poll_once())
    await asyncio.sleep(0.03)
    await made.press(LOUDER)
    assert made.results()[-1]["state_confirmed"] is True
    assert await poll is False
    assert made.broker.current_state.device_volume_percent == 40
    assert made.shown("volume_percent")[-1] == 40


async def test_no_poll_speaks_while_a_command_runs(made):
    made.spotify.latency = 0.1
    press = asyncio.ensure_future(made.press(LOUDER))
    await asyncio.sleep(0.02)
    asked = len(made.spotify.asked)
    assert await made.poller.poll_once() is False
    assert len(made.spotify.asked) == asked
    await press
    assert made.broker.current_state.device_volume_percent == 40


@pytest.mark.parametrize(
    ("command", "setting", "old", "field", "new"),
    [(LOUDER, "volume", 30, "device_volume_percent", 40), ("pause", "is_playing", True, "is_playing", False)],
)
async def test_an_older_answer_after_the_confirmation_does_not_count(made, monkeypatch, command, setting, old, field, new):
    await made.press(command)
    made.spotify.older[setting] = old
    await made.poller.poll_once()
    assert getattr(made.broker.current_state, field) == new
    # Later the same answer means that somebody changed it back.
    later = time.monotonic() + broker.OLD_ANSWER_SECONDS + 1
    monkeypatch.setattr(made.broker, "_clock", lambda: later)
    await made.poller.poll_once()
    assert getattr(made.broker.current_state, field) == old


async def test_a_new_value_from_somebody_else_counts_at_once(made):
    await made.press(LOUDER)
    made.spotify.volume = 55
    await made.poller.poll_once()
    assert made.broker.current_state.device_volume_percent == 55


async def test_back_to_the_volume_before_is_a_command_like_any_other(made):
    await made.press(LOUDER)
    await made.press(("volume_set", {"volume_percent": 30}))
    assert made.results()[-1]["state_confirmed"] is True
    assert made.broker.current_state.device_volume_percent == 30
    assert made.shown("volume_percent")[-1] == 30


async def test_the_song_before_a_skip_does_not_come_back(made):
    await made.press("next")
    assert made.broker.current_state.item_id == "b"
    moves, made.spotify.moves = made.spotify.moves, made.spotify.moves[:1]
    assert await made.poller.poll_once() is False
    assert made.broker.current_state.item_id == "b"
    made.spotify.moves = moves
    await made.poller.poll_once()
    assert made.broker.current_state.item_id == "b"


async def test_a_refresh_request_waits_for_the_command(made):
    made.spotify.latency = 0.05
    press = asyncio.ensure_future(made.press(LOUDER))
    await asyncio.sleep(0.02)
    await command_flow.handle_mqtt_request({"type": "refresh", "request_id": "r"})
    await press
    assert made.shown("volume_percent")[-1] == 40


async def test_a_late_look_of_a_rest_command_is_dropped_too(made):
    made.spotify.held_back[PLAYER] = [0.4]
    look = asyncio.ensure_future(knob_state.delayed_refresh_and_publish(made.client, 0))
    await asyncio.sleep(0.03)
    await made.press(LOUDER)
    await look
    assert made.broker.current_state.device_volume_percent == 40


def test_every_rest_control_counts_as_a_command():
    changing = [
        route for route in [*routes_playback.router.routes, *routes_library.router.routes]
        if route.path.startswith("/v1/control/") or route.path == "/v1/knob/command" or (route.path == "/v1/target" and "POST" in route.methods)
    ]
    assert len(changing) >= 9
    for route in changing:
        assert runtime.running_command in [dependency.call for dependency in route.dependant.dependencies], route.path
