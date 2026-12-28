"""Whether the songs beside the playing one are liked, in the same request."""

import pytest

from app import knob_state
from app.broker import StatePoller
from app.hearts import HOLD_SECONDS, KEEP_SECONDS, MOST_IDS, Hearts
from app.models import PlaybackSnapshot
from slow_spotify import Bridge, SlowSpotify
from test_quiet_polls import later

HEART = "/me/tracks/contains"


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    bridge.spotify.liked = {"b", "d"}
    await bridge.start()
    bridge.poller = StatePoller(lambda: knob_state.regular_look(bridge.client), bridge.broker, 5)
    return bridge


def last_state(made):
    return [message for _, topic, message in made.mqtt.sent if topic == "state"][-1]


def hearts_of(made):
    return [params["ids"] for _, path, params in made.spotify.asked if path == HEART]


async def test_the_next_look_brings_the_hearts_of_the_neighbours(made):
    await made.poller.poll_once()
    assert hearts_of(made) == ["a,b,c,d,e"]
    state = last_state(made)
    assert (state["track"]["saved"], state["next_track"]["saved"]) == (False, True)
    assert [track["saved"] for track in state["upcoming"]] == [False, True, False]
    assert state["previous_track"] is None
    later(made, 5)
    await made.poller.poll_once()
    assert len(hearts_of(made)) == 1


async def test_after_a_skip_the_heart_is_there_without_an_answer(made):
    await made.poller.poll_once()
    made.spotify.failures[HEART] = [500]
    await made.press("next")
    state = last_state(made)
    assert (state["track"]["id"], state["track"]["saved"]) == ("b", True)
    assert (state["previous_track"]["id"], state["previous_track"]["saved"]) == ("a", False)


async def test_a_skip_costs_one_question_for_all_of_them(made):
    await made.poller.poll_once()
    made.spotify.asked.clear()
    await made.press("next")
    assert len(hearts_of(made)) == 1
    assert hearts_of(made)[0].split(",")[0] == "b"
    assert "a" in hearts_of(made)[0].split(",")


async def test_the_key_is_left_out_when_nobody_knows(made):
    made.spotify.failures[HEART] = [500, 500]
    await made.broker.publish_if_changed(await made.client.current_playback(), force=True)
    state = last_state(made)
    assert "saved" not in state["next_track"]
    assert all("saved" not in track for track in state["upcoming"])


async def test_a_heart_of_the_next_song_given_elsewhere_shows(made):
    await made.poller.poll_once()
    made.spotify.liked.add("c")
    later(made, 31)
    await made.poller.poll_once()
    assert last_state(made)["upcoming"][0]["saved"] is True


async def test_a_heart_changes_the_hash_of_the_message(made):
    await made.poller.poll_once()
    first = last_state(made)["payload_hash"]
    await made.broker.set_heart("b", False)
    assert last_state(made)["next_track"]["saved"] is False
    assert last_state(made)["payload_hash"] != first


def test_a_held_heart_wins_and_then_the_answers_count():
    now = [0.0]
    hearts = Hearts(clock=lambda: now[0])
    hearts.hold("a", True)
    hearts.hold("b", False)
    hearts.learn({"a": False, "b": True, "c": True})
    assert (hearts.of("a"), hearts.of("b"), hearts.of("c")) == (True, False, True)
    now[0] = HOLD_SECONDS + 1
    assert (hearts.of("a"), hearts.of("b")) == (True, False)  # Until somebody asks again.
    hearts.learn({"a": False})
    assert hearts.of("a") is False
    now[0] += KEEP_SECONDS + 1
    assert hearts.of("a") is None


def test_one_request_never_holds_more_ids_than_spotify_takes():
    hearts = Hearts()
    hearts.other_ids = lambda song: [f"{song}-{n}" for n in range(20)]
    state = PlaybackSnapshot(item_id="a", next_track={"id": "b"}, upcoming=[{"id": "c"}, {"id": "d"}])
    ids = hearts.worth_asking(state)
    assert (ids[0], len(ids)) == ("a", MOST_IDS)
