"""After a reconnect every retained message goes out again."""

import asyncio

import pytest

from slow_spotify import Bridge, SlowSpotify


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    bridge.broker._mqtt_loop = asyncio.get_running_loop()
    bridge.broker.set_mqtt_config_factory(lambda: {"config": 1})
    bridge.mqtt.subscribe = lambda *_args, **_options: None
    await bridge.start()
    return bridge


async def connect(made):
    made.mqtt.sent.clear()
    made.broker._on_mqtt_connect(made.mqtt, None, None, 0, None)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await asyncio.gather(*made.broker._background_tasks)
    return [(topic, message) for _, topic, message in made.mqtt.sent]


async def test_every_topic_comes_again(made):
    await made.broker.publish_mqtt_config()
    await made.broker.publish_mqtt_retained("library/playlists", {"hash": "h", "items": []})
    assert await connect(made) == []  # The first time everything has just been sent.
    made.broker._on_mqtt_disconnect(None, None, None, 7, None)
    topics = [topic for topic, _ in await connect(made)]
    assert {"config", "state", "control_state", "status", "scene", "playlists", "playback"} <= set(topics)


async def test_what_was_sent_without_a_connection_is_not_lost(made):
    await connect(made)
    made.broker._on_mqtt_disconnect(None, None, None, 7, None)
    await made.press(("volume_set", {"volume_percent": 44}))
    messages = dict(await connect(made))
    assert messages["control_state"]["device"]["volume_percent"] == 44


async def test_the_song_goes_on_meanwhile(made):
    await connect(made)
    before = made.broker.current_state.progress_ms
    made.broker.current_state_at_monotonic -= 30
    assert dict(await connect(made))["state"]["progress_ms"] >= before + 30_000
