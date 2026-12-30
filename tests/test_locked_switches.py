"""After the end of a playlist Spotify goes on with similar songs, and lets nobody change shuffle or repeat there."""

import pytest

from app import knob_state
from app.broker import StatePoller
from app.spotify import normalize_playback
from slow_spotify import Bridge, SlowSpotify

SIMILAR_SONGS = {"resuming": True, "toggling_repeat_context": True, "toggling_repeat_track": True, "toggling_shuffle": True}


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    bridge.poller = StatePoller(lambda: knob_state.regular_look(bridge.client), bridge.broker, 5)
    return bridge


def shown(made):
    return [message for _, topic, message in made.mqtt.sent if topic == "control_state"]


async def test_the_knob_hears_of_the_lock_and_of_its_end(made):
    made.spotify.disallows = {"resuming": True}
    await made.start()
    await made.poller.poll_once()
    await made.broker.look(made.client.current_playback, force=True)
    assert (shown(made)[-1]["shuffle_locked"], shown(made)[-1]["repeat_locked"]) == (False, False)
    made.spotify.disallows = SIMILAR_SONGS
    await made.poller.poll_once()
    assert (shown(made)[-1]["shuffle_locked"], shown(made)[-1]["repeat_locked"]) == (True, True)
    made.spotify.disallows = {}
    await made.poller.poll_once()
    assert (shown(made)[-1]["shuffle_locked"], shown(made)[-1]["repeat_locked"]) == (False, False)


async def test_it_is_left_out_when_spotify_does_not_say(made):
    await made.start()
    await made.broker.look(made.client.current_playback, force=True)
    assert "shuffle_locked" not in shown(made)[-1] and "repeat_locked" not in shown(made)[-1]


@pytest.mark.parametrize(
    ("disallows", "shuffle", "repeat"),
    [
        ({"toggling_shuffle": True}, True, False),
        ({"toggling_repeat_context": True}, False, False),  # one song can still be repeated
        ({"toggling_repeat_context": True, "toggling_repeat_track": True}, False, True),
        (None, False, False),
        ("all", False, False),
    ],
)
def test_each_switch_is_told_for_itself(disallows, shuffle, repeat):
    state = normalize_playback({"is_playing": True, "actions": {"disallows": disallows}})
    assert (state.shuffle_locked, state.repeat_locked) == (shuffle, repeat)


def test_an_advertisement_says_nothing_about_the_music():
    state = normalize_playback({"is_playing": True, "currently_playing_type": "ad", "actions": {"disallows": SIMILAR_SONGS}})
    assert (state.shuffle_locked, state.repeat_locked) == (None, None)
