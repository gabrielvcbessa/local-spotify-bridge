import json

from app import knob_state
from app.broker import ConnectionBroker
from app.config import Settings
from app.freshness import FreshnessPublisher
from app.mqtt_contract import MQTT_KNOB_FEATURES


class FakeMqtt:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))


class Harness:
    def __init__(self, *, online=True):
        self.now = 100.0
        self.next_check = 5.0
        self.online = online
        self.broker = ConnectionBroker(Settings(MQTT_ENABLED=True, _env_file=None))
        self.broker._mqtt_client = self.mqtt = FakeMqtt()
        self.broker.mqtt_connected = True
        self.publisher = FreshnessPublisher(
            self.broker,
            next_check_seconds=lambda: self.next_check,
            knob_online=lambda: self.online,
            clock=lambda: self.now,
        )

    def check(self, at_ms):
        self.broker.mark_playback_check_succeeded()
        self.broker.last_playback_check_at_ms = at_ms


def test_freshness_payload_matches_the_contract():
    harness = Harness()
    assert harness.publisher.tick() is False

    harness.check(1_798_127_209_911)
    assert harness.publisher.tick() is True

    [(topic, payload, qos, retain)] = harness.mqtt.published
    assert (topic, qos, retain) == ("rotary/knob/freshness", 0, False)
    assert json.loads(payload) == {
        "schema_version": 2,
        "as_of_ms": 1_798_127_209_911,
        "next_check_s": 5,
        "ok": True,
    }


def test_freshness_is_limited_to_one_message_every_five_seconds():
    harness = Harness()
    harness.check(1)
    assert harness.publisher.tick()
    harness.now += 2
    harness.check(2)
    assert not harness.publisher.tick()
    harness.now += 3
    # The check that came too early is not lost.
    assert harness.publisher.tick()
    assert json.loads(harness.mqtt.published[-1][1])["as_of_ms"] == 2


def test_freshness_heartbeat_runs_only_while_a_knob_is_online():
    harness = Harness()
    harness.next_check = 60
    harness.check(1)
    harness.publisher.tick()
    published_at = []
    for _ in range(60):
        harness.now += 1
        harness.next_check -= 1
        if harness.publisher.tick():
            published_at.append(harness.now - 100)
    assert published_at == [28, 56]

    harness.online = False
    harness.now += 60
    harness.next_check = 5
    assert not harness.publisher.tick()


def test_freshness_stays_silent_when_checks_fail_or_are_overdue():
    harness = Harness()
    harness.check(1)
    harness.publisher.tick()

    harness.now += 60
    harness.broker.mark_playback_check_failed()
    assert not harness.publisher.tick()

    harness.broker.playback_check_ok = True
    harness.next_check = -11
    assert not harness.publisher.tick()


def test_freshness_is_advertised():
    config = knob_state.mqtt_knob_config()

    assert "freshness" in MQTT_KNOB_FEATURES
    assert config["topics"]["freshness"] == "rotary/knob/freshness"
    assert config["retain"]["freshness"] is False
