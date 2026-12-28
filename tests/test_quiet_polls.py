"""The regular look asks only what can have changed, and sends only what did."""

import json
import time

import httpx
import pytest

from app import background, command_flow, knob_state, runtime
from app.broker import StatePoller
from app.freshness import FreshnessPublisher
from slow_spotify import Bridge, SlowSpotify

PLAYER, QUEUE, HEART = "/me/player", "/me/player/queue", "/me/tracks/contains"


async def bridge(monkeypatch, **spotify):
    made = Bridge(monkeypatch, SlowSpotify(latency=0.0, **spotify))
    monkeypatch.setattr(knob_state, "_status_sent", None)
    made.broker.set_mqtt_request_handler(command_flow.handle_mqtt_request)
    await made.start()
    made.poller = StatePoller(lambda: knob_state.regular_look(made.client), made.broker, 5)
    return made


def later(made, seconds):
    """As if this much time had passed for everybody."""
    state, line, broker = made.broker.current_state, made.broker._line, made.broker
    broker.current_state_at_monotonic -= seconds
    broker._sent_progress = (broker._sent_progress[0], broker._sent_progress[1] - seconds)
    broker._line = line.model_copy(update={
        "queue_asked_at": line.queue_asked_at and line.queue_asked_at - seconds,
        "heart_asked_at": line.heart_asked_at and line.heart_asked_at - seconds,
    })
    made.spotify.started -= seconds
    assert state is not None


async def poll(made, times=1, every=5.0):
    made.spotify.asked.clear()
    for _ in range(times):
        later(made, every)
        await made.poller.poll_once()
        await knob_state.publish_status_if_changed()
    return made.spotify.paths()


def topics(made):
    return [topic for _, topic, _ in made.mqtt.sent]


async def test_a_minute_of_one_song(monkeypatch):
    made = await bridge(monkeypatch)
    await poll(made)  # The hearts of the next songs.
    made.mqtt.sent.clear()
    paths = await poll(made, 12)
    assert (paths.count(PLAYER), paths.count(QUEUE), paths.count(HEART)) == (12, 4, 2)
    assert topics(made) == []


async def test_freshness_still_tells_the_knob_that_all_is_well(monkeypatch):
    made = await bridge(monkeypatch)
    now = [100.0]
    freshness = FreshnessPublisher(made.broker, next_check_seconds=lambda: 5.0, knob_online=lambda: True, clock=lambda: now[0])
    made.broker.mqtt_connected = True
    made.mqtt.sent.clear()
    for _ in range(12):
        made.broker.playback_check_ok = None
        await poll(made)
        now[0] += 5
        made.broker.last_playback_check_at_ms = int(now[0] * 1000)
        freshness.tick()
    assert topics(made).count("freshness") == 12


async def test_a_new_song_brings_its_queue_and_its_heart_at_once(monkeypatch):
    made = await bridge(monkeypatch)
    made.spotify.moves.append((time.monotonic(), 1))
    assert sorted(await poll(made)) == sorted([PLAYER, QUEUE, HEART])
    assert (made.broker.current_state.item_id, made.broker.current_state.next_track["id"]) == ("b", "c")


@pytest.mark.parametrize("change", [{"shuffle": True}, {"repeat": "context"}])
async def test_another_order_asks_for_the_queue(monkeypatch, change):
    made = await bridge(monkeypatch)
    vars(made.spotify).update(change)
    assert QUEUE in await poll(made)


async def test_a_queue_of_another_song_is_asked_again_at_the_next_look(monkeypatch):
    made = await bridge(monkeypatch)
    real, late = made.spotify.act, [True, True]

    def act(path, request):
        answer = real(path, request)
        if path == QUEUE and late:
            late.pop()
            return httpx.Response(200, json=json.loads(answer.content) | {"currently_playing": {"id": "zz", "name": "Another"}, "queue": []})
        return answer

    made.spotify.act = act
    made.spotify.moves.append((time.monotonic(), 1))
    assert QUEUE in await poll(made)
    assert QUEUE in await poll(made)
    assert QUEUE in await poll(made)
    assert QUEUE not in await poll(made)
    assert made.broker.current_state.next_track["id"] == "c"


async def test_a_song_added_to_the_queue_shows_after_a_while(monkeypatch):
    made = await bridge(monkeypatch)
    made.spotify.queued["b"] = made.spotify.playing(9)
    await poll(made, 4)
    assert made.broker.current_state.next_track["id"] == made.spotify.playing(9)["id"]


async def test_a_display_that_wakes_up_gets_everything_new(monkeypatch):
    made = await bridge(monkeypatch)
    asked = []
    monkeypatch.setattr(background.poller, "request_immediate_check", lambda: asked.append(True))
    background.display_woke()
    assert asked
    assert sorted(await poll(made)) == sorted([PLAYER, QUEUE, HEART])


async def test_a_jump_in_the_song_is_news(monkeypatch):
    made = await bridge(monkeypatch)
    made.mqtt.sent.clear()
    made.spotify.started -= 60
    await poll(made)
    assert "control_state" in topics(made)


async def test_the_word_about_the_last_command_stays(monkeypatch):
    made = await bridge(monkeypatch)
    await made.press(("volume_set", {"volume_percent": 40}))
    statuses = [message for _, topic, message in made.mqtt.sent if topic == "status"]
    assert [status["last_command"].get("phase") for status in statuses] == ["pending", "accepted", "confirmed"]
    made.mqtt.sent.clear()
    await poll(made, 4)
    assert "status" not in topics(made)


async def test_a_problem_that_is_over_is_told(monkeypatch):
    made = await bridge(monkeypatch)
    await knob_state.publish_status_if_changed()
    made.broker.last_spotify_error = "devices: 502"
    await knob_state.publish_status_if_changed()
    await poll(made)
    states = [message["runtime"]["reachable"] for _, topic, message in made.mqtt.sent if topic == "status"]
    assert states[-2:] == [False, True]


async def test_a_refresh_request_sends_everything(monkeypatch):
    made = await bridge(monkeypatch)
    made.mqtt.sent.clear()
    made.spotify.asked.clear()
    await made.broker._handle_mqtt_message("rotary/knob/request", json.dumps({"type": "refresh", "request_id": "1"}))
    assert {"state", "control_state", "status", "scene"} <= set(topics(made))
    assert sorted(made.spotify.paths()) == sorted([PLAYER, QUEUE, HEART])
    assert runtime.broker is made.broker


async def test_a_song_without_an_answer_is_not_asked_about_at_every_poll(monkeypatch):
    """Spotify answers for the playing song only."""
    made = await bridge(monkeypatch)
    made.broker.hearts._known.clear()
    made.broker.hearts._asked.clear()
    real = made.spotify.act

    def act(path, request):
        return httpx.Response(200, json=[True]) if path == "/me/tracks/contains" else real(path, request)

    made.spotify.act = act
    for _ in range(5):
        await made.poller.poll_once()
    assert made.spotify.paths().count(HEART) == 1
