"""Spotify's own mix, which it names in the player but does not document. The bridge can only show it."""

import httpx
import pytest

from app import knob_state
from app.broker import StatePoller
from slow_spotify import Bridge, SlowSpotify


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    bridge.poller = StatePoller(lambda: knob_state.regular_look(bridge.client), bridge.broker, 5)
    return bridge


def shown(made):
    return [message for _, topic, message in made.mqtt.sent if topic == "control_state"]


async def test_it_is_left_out_when_spotify_does_not_send_it(made):
    await made.start()
    await made.broker.look(made.client.current_playback, force=True)
    assert "smart_shuffle" not in shown(made)[-1]


async def test_a_change_of_it_is_news(made):
    made.spotify.shuffle, made.spotify.smart_shuffle = True, False
    await made.start()
    await made.poller.poll_once()
    made.spotify.smart_shuffle = True
    await made.poller.poll_once()
    assert [message["smart_shuffle"] for message in shown(made)][-1] is True
    assert shown(made)[-1]["shuffle"] is True
    made.spotify.smart_shuffle = False
    await made.poller.poll_once()
    assert shown(made)[-1]["smart_shuffle"] is False


@pytest.mark.parametrize("value", ["yes", 1, None])
async def test_another_kind_of_value_is_left_out(made, value):
    real = made.spotify.act

    def act(path, request):
        answer = real(path, request)
        return httpx.Response(200, json=answer.json() | {"smart_shuffle": value}) if path == "/me/player" else answer

    made.spotify.act = act
    await made.start()
    assert made.broker.current_state.smart_shuffle is None


async def test_shuffle_that_does_not_go_off_is_not_called_done(made):
    made.spotify.shuffle, made.spotify.smart_shuffle = True, True
    await made.start()
    real = made.spotify.act
    made.spotify.act = lambda path, request: httpx.Response(204) if path == "/me/player/shuffle" else real(path, request)
    await made.press(("shuffle_set", {"enabled": False}))
    result = made.results()[-1]
    assert (result["ok"], result["state_confirmed"], result["confirmation_reason"]) == (False, False, "shuffle_mismatch")
    assert result["error_envelope"]["code"] == "failed"
    assert (shown(made)[-1]["shuffle"], shown(made)[-1]["smart_shuffle"]) == (True, True)
