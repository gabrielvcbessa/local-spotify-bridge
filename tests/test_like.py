"""A like is answered when Spotify took it. The knob never sees the old heart again, unless it is the truth."""

import asyncio

import pytest

from app import command_flow, hearts, knob_state
from app.broker import StatePoller
from slow_spotify import Bridge, SlowSpotify

SAVED, CONTAINS = "/me/tracks", "/me/tracks/contains"
REAL_PAUSES = command_flow.LIKE_CHECK_PAUSES
LIKE, UNLIKE = "save_current_track", "unsave_current_track"


@pytest.fixture
async def made(monkeypatch):
    monkeypatch.setattr(command_flow, "LIKE_CHECK_PAUSES", (0.1, 0.1))
    bridge = Bridge(monkeypatch, SlowSpotify())
    await bridge.start()
    bridge.poller = StatePoller(lambda: knob_state.regular_look(bridge.client), bridge.broker, 5)
    return bridge


async def test_the_answer_comes_when_spotify_took_it(made):
    made.spotify.older["liked"] = set()  # Spotify itself still says so.
    press = asyncio.ensure_future(made.press(LIKE))
    await asyncio.sleep(0.08)
    assert made.spotify.paths() == [SAVED]
    result = made.results()[-1]
    assert (result["ok"], result["state_confirmed"], result["track_saved"]) == (True, True, True)
    assert result["confirmation_reason"] == "accepted_by_spotify"
    assert made.shown("track_saved") == [True]
    made.spotify.older.clear()
    await press


async def test_the_state_goes_out_before_the_result(made):
    await made.press(LIKE)
    topics = [topic for _, topic, _ in made.mqtt.sent]
    assert topics.index("state") < topics.index("command_result")


async def test_a_poll_with_the_old_answer_does_not_bring_the_old_heart_back(made):
    made.spotify.older["liked"] = set()
    press = asyncio.ensure_future(made.press(LIKE))
    await asyncio.sleep(0.06)
    await made.poller.poll_once()
    assert made.broker.current_state.item_saved is True
    made.spotify.older.clear()
    await press
    assert made.shown("track_saved") == [True]
    assert made.spotify.paths().count(CONTAINS) == 2  # The poll's, and one check.


async def test_a_refused_like_changes_nothing(made):
    made.spotify.failures[SAVED] = [403]
    await made.press(LIKE)
    result = made.results()[-1]
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "not_allowed")
    assert made.shown("track_saved") in ([], [False])
    assert made.broker.current_state.item_saved is False


async def test_a_like_that_never_arrives_is_taken_back(made):
    made.spotify.older["liked"] = set()
    await made.press(LIKE)
    assert made.shown("track_saved") == [True, False]
    assert made.broker.current_state.item_saved is False


async def test_like_and_unlike_right_after_each_other(made):
    await made.press(LIKE, UNLIKE)
    assert [result["track_saved"] for result in made.results()] == [True, False]
    assert made.shown("track_saved") == [True, False]
    assert made.spotify.liked == set()


async def test_a_like_for_another_song_leaves_this_one_alone(made):
    await made.press((LIKE, {"track_id": "z"}))
    assert made.results()[-1]["ok"] is True
    assert made.broker.current_state.item_saved is False


async def test_a_heart_given_on_the_phone_shows_with_the_next_poll(made):
    made.spotify.liked.add("a")
    assert await made.poller.poll_once() is True
    assert made.shown("track_saved") == [True]


async def test_a_failed_question_does_not_empty_the_heart(made):
    made.spotify.liked.add("a")
    await made.poller.poll_once()
    made.spotify.failures[CONTAINS] = [500]
    await made.poller.poll_once()
    assert made.broker.current_state.item_saved is True


async def test_the_heart_stays_through_a_volume_command(made):
    await made.press(LIKE)
    await made.press(("volume_set", {"volume_percent": 44}))
    assert made.broker.current_state.item_saved is True


async def test_a_like_does_not_turn_the_song_back(made):
    """The place in the song is from the last look, which can be long ago."""
    before = made.broker.current_state.progress_ms
    made.broker.current_state_at_monotonic -= 20
    await made.press(LIKE)
    assert made.shown("progress_ms")[0] >= before + 20_000


def test_the_heart_is_held_until_the_last_check():
    """Seen live: 16 seconds after an accepted like, the list still said no."""
    assert REAL_PAUSES[0] + REAL_PAUSES[1] > 20
    assert sum(REAL_PAUSES) < hearts.HOLD_SECONDS


async def test_several_likes_are_held_at_once(made, monkeypatch):
    """One song liked, a skip, the next one liked, and back: Spotify's list still denies both."""
    made.spotify.older["liked"] = set()
    monkeypatch.setattr(command_flow, "LIKE_CHECK_PAUSES", (30,))
    try:
        first = asyncio.ensure_future(made.press(LIKE))
        await asyncio.sleep(0.1)
        made.spotify.moves.append((0.0, 1))
        await made.poller.poll_once()
        assert made.broker.current_state.item_id == "b"
        second = asyncio.ensure_future(made.press(LIKE))
        await asyncio.sleep(0.1)
        states = [message for _, topic, message in made.mqtt.sent if topic == "state"]
        assert states[-1]["track"]["saved"] is True
        assert states[-1]["previous_track"]["saved"] is True
        made.spotify.moves = made.spotify.moves[:1]
        await made.poller.poll_once()
        assert (made.broker.current_state.item_id, made.broker.current_state.item_saved) == ("a", True)
    finally:
        for task in (first, second, *made.broker._background_tasks):
            task.cancel()


async def test_the_likes_of_two_songs_are_held(made):
    await made.broker.set_heart("first", True)
    await made.broker.set_heart("second", True)
    assert made.broker.hearts.is_held("first", True) and made.broker.hearts.is_held("second", True)
    state = made.broker.current_state
    for song in ("first", "second"):
        await made.broker.publish_if_changed(state.model_copy(update={"item_id": song, "item_saved": False}))
        assert made.broker.current_state.item_saved is True


async def test_a_held_heart_wins_beside_the_playing_song_too(made):
    """Spotify's list still denies the like. The next song and the one before keep it all the same."""
    made.spotify.older["liked"] = set()
    await made.broker.set_heart("b", True)
    await made.poller.poll_once()
    state = [message for _, topic, message in made.mqtt.sent if topic == "state"][-1]
    assert (state["track"]["saved"], state["next_track"]["saved"]) == (False, True)
    assert [track["saved"] for track in state["upcoming"]] == [False] * 3


async def test_an_unlike_takes_every_id_of_the_recording_out(made):
    """The song was liked under the id of another album. The knob shows it as liked, so an unlike has to end that."""
    made.broker.editions.learn("a-live", {"id": "a", "title": "A"})
    made.spotify.liked.add("a-live")
    await made.broker.look(made.client.current_playback, force=True)
    assert made.broker.current_state.item_saved is True
    await made.press(UNLIKE)
    assert made.spotify.liked == set()
    assert made.broker.current_state.item_saved is False
    await made.press(LIKE)
    assert made.spotify.liked == {"a"}
