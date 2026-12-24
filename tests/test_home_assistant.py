import json

import pytest

from app.broker import ConnectionBroker
from app.config import Settings
from app.home_assistant import HomeAssistantDiscovery
from app.store import RuntimeStore


class FakeMqtt:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, retain))

    def retained(self):
        state = {}
        for topic, payload, retain in self.published:
            if retain:
                state[topic] = payload
        return {topic: payload for topic, payload in state.items() if payload != ""}


class Harness:
    def __init__(self, tmp_path, **settings):
        self.now = 0.0
        self.settings = Settings(
            MQTT_ENABLED=True, DATA_PATH=str(tmp_path / "state.json"), _env_file=None, **settings
        )
        self.store = RuntimeStore(self.settings)
        self.broker = ConnectionBroker(self.settings)
        self.broker._mqtt_client = self.mqtt = FakeMqtt()
        self.broker.mqtt_connected = True
        self.discovery = HomeAssistantDiscovery(
            self.settings,
            self.broker,
            self.store,
            spotify_configured=lambda: True,
            build_commit=lambda: "0123456789abcdef",
            clock=lambda: self.now,
        )
        self.discovery.register()


ON = {"HOME_ASSISTANT_DISCOVERY_ENABLED": True}


@pytest.mark.asyncio
async def test_discovery_describes_one_knob_and_one_bridge(tmp_path):
    harness = Harness(tmp_path, **ON)
    await harness.discovery.on_connect()

    configs = {
        topic: json.loads(payload)
        for topic, payload in harness.mqtt.retained().items()
        if topic.startswith("homeassistant/")
    }
    by_id = {config["unique_id"]: config for config in configs.values()}
    # These ids are stored by Home Assistant. Changing one here loses the history of an entity.
    assert set(by_id) == {
        "local_spotify_bridge_rotary_knob_battery",
        "local_spotify_bridge_rotary_knob_charging",
        "local_spotify_bridge_rotary_knob_signal",
        "local_spotify_bridge_rotary_knob_online",
        "local_spotify_bridge_rotary_knob_firmware",
        "local_spotify_bridge_rotary_knob_last_report",
        "local_spotify_bridge_online",
        "local_spotify_bridge_spotify_connected",
        "local_spotify_bridge_last_check",
        "local_spotify_bridge_last_error",
        "local_spotify_bridge_play_pause",
        "local_spotify_bridge_next",
        "local_spotify_bridge_previous",
    }
    assert {tuple(config["device"]["identifiers"]) for config in configs.values()} == {
        ("local_spotify_bridge",),
        ("local_spotify_bridge_rotary_knob",),
    }
    assert "homeassistant/sensor/local_spotify_bridge_rotary_knob/battery/config" in configs
    assert by_id["local_spotify_bridge_rotary_knob_battery"]["state_topic"] == "rotary/knob/telemetry"
    assert harness.broker._mqtt_last_will == ("local-spotify-bridge/availability", "offline")
    assert harness.mqtt.retained()["local-spotify-bridge/availability"] == "online"


@pytest.mark.asyncio
async def test_custom_prefix_is_used_and_the_old_one_is_removed(tmp_path):
    first = Harness(tmp_path, **ON)
    await first.discovery.on_connect()
    second = Harness(tmp_path, HOME_ASSISTANT_DISCOVERY_PREFIX="ha/", **ON)
    second.mqtt.published = list(first.mqtt.published)
    await second.discovery.on_connect()

    topics = [topic for topic in second.mqtt.retained() if topic.endswith("/config")]
    assert topics and all(topic.startswith("ha/") for topic in topics)


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_store", [False, True])
async def test_switching_off_removes_every_retained_message(tmp_path, lose_store):
    first = Harness(tmp_path, **ON)
    await first.discovery.on_connect()
    await first.discovery.on_knob_telemetry("{}", False)
    if lose_store:
        (tmp_path / "state.json").unlink()
    second = Harness(tmp_path)
    second.mqtt.published = list(first.mqtt.published)
    assert second.mqtt.retained()

    await second.discovery.on_connect()

    assert second.mqtt.retained() == {}
    assert second.store.get_home_assistant_topics() == []
    assert second.broker._mqtt_last_will is None
    assert second.broker._mqtt_topic_handlers == {}


@pytest.mark.asyncio
async def test_retained_knob_report_does_not_look_new(tmp_path):
    harness = Harness(tmp_path, **ON)
    await harness.discovery.on_connect()

    await harness.discovery.on_knob_telemetry('{"battery_level":50}', True)
    assert "local-spotify-bridge/knob_report" not in harness.mqtt.retained()

    await harness.discovery.on_knob_telemetry('{"battery_level":50}', False)
    assert "+00:00" in harness.mqtt.retained()["local-spotify-bridge/knob_report"]


@pytest.mark.asyncio
async def test_bridge_state_is_published_on_change_and_otherwise_rarely(tmp_path):
    harness = Harness(tmp_path, **ON)

    def states():
        return [json.loads(p) for t, p, _ in harness.mqtt.published if t == "local-spotify-bridge/bridge_state"]

    await harness.discovery.on_connect()
    assert states() == [{"spotify_connected": None, "last_check_at": None, "last_error_code": "none"}]

    harness.broker.mark_playback_check_succeeded()
    harness.discovery.tick()
    assert states()[-1]["spotify_connected"] is True
    for _ in range(50):
        harness.now += 1
        harness.broker.mark_playback_check_succeeded()
        harness.discovery.tick()
    assert len(states()) == 2

    harness.broker.mark_spotify_error(RuntimeError("down"))
    harness.broker.mark_playback_check_failed()
    harness.discovery.tick()
    assert states()[-1]["spotify_connected"] is False
    assert states()[-1]["last_error_code"] == "failed"
    harness.now += 61
    harness.discovery.tick()
    assert len(states()) == 4


@pytest.mark.asyncio
async def test_buttons_use_the_command_path_on_their_own_topics(tmp_path):
    harness = Harness(tmp_path, **ON)
    commands = []

    async def handler(command):
        assert harness.broker._mqtt_command_lock.locked()
        commands.append(command)
        return {"state_confirmed": True}

    harness.broker.set_mqtt_command_handler(handler)
    topic = "local-spotify-bridge/ha/command"
    for payload in ("play_pause", "next", "previous"):
        await harness.broker._handle_mqtt_message(topic, payload)
    assert [command["type"] for command in commands] == ["play_pause", "next", "previous"]
    assert len({command["request_id"] for command in commands}) == 3

    await harness.broker._handle_mqtt_message(topic, "next", retained=True)
    await harness.broker._handle_mqtt_message(topic, '{"type":"volume_set","volume_percent":100}')
    assert len(commands) == 3

    assert {topic for topic, _, _ in harness.mqtt.published} == {"local-spotify-bridge/ha/command_result"}
    # A button in Home Assistant is no sign that somebody looks at the knob.
    assert harness.broker.last_mqtt_activity_at is None


def test_subscriptions_grow_only_when_enabled(tmp_path):
    class Client(FakeMqtt):
        def __init__(self):
            super().__init__()
            self.topics = []

        def subscribe(self, topic, qos=0):
            self.topics.append(topic)

    for settings, extra in ((ON, {"rotary/knob/telemetry", "local-spotify-bridge/ha/command"}), ({}, set())):
        client = Client()
        Harness(tmp_path, **settings).broker._on_mqtt_connect(client, None, None, 0, None)
        assert set(client.topics) - {f"rotary/knob/{leaf}" for leaf in ("command", "request", "availability")} == extra
