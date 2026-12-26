import asyncio
import json
import time

import pytest

import app.broker as broker_module
from app.broker import ConnectionBroker
from app.config import Settings


class FakeMqtt:
    def __init__(self):
        self.results = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.results.append((time.monotonic(), json.loads(payload)))


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setattr(broker_module, "COMMAND_RESULT_DEADLINE_SECONDS", 0.1)
    broker = ConnectionBroker(Settings(MQTT_ENABLED=True, _env_file=None))
    broker._mqtt_client = FakeMqtt()
    broker.last_mqtt_availability = {"online": True, "display": "active"}
    return broker


def send(broker, request_id="r1", command_type="next", **options):
    payload = json.dumps({"type": command_type, "request_id": request_id})
    return broker._handle_mqtt_message("rotary/knob/command", payload, **options)


def test_the_deadline_leaves_time_before_the_knob_gives_up():
    assert broker_module.COMMAND_RESULT_DEADLINE_SECONDS < 4.5


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_slow_command_is_reported_as_unconfirmed_and_still_finishes(broker, accepted):
    finished = []

    async def handler(command):
        if accepted:
            broker.mark_mqtt_command_accepted()
        await asyncio.sleep(0.25)
        finished.append(command["request_id"])
        return {"state_confirmed": True}

    broker.set_mqtt_command_handler(handler)
    started_at = time.monotonic()
    await send(broker)

    [(sent_at, result)] = broker._mqtt_client.results
    assert 0.09 < sent_at - started_at < 0.24
    assert finished == ["r1"]
    assert result["request_id"] == "r1"
    assert result["command"] == "next"
    assert result["phase"] == ("accepted" if accepted else "pending")
    assert result["state_confirmed"] is False
    assert result["confirmation_reason"] == "deadline_reached"
    # Not confirmed is not the same as failed.
    assert result["ok"] is True
    assert "error" not in result and "error_envelope" not in result

    # A repeated request gets the real result from now on.
    await send(broker)
    assert broker._mqtt_client.results[-1][1]["state_confirmed"] is True
    assert finished == ["r1"]


@pytest.mark.asyncio
async def test_waiting_behind_another_command_counts(broker):
    order = []

    async def handler(command):
        await asyncio.sleep(0.15)
        order.append(command["request_id"])
        return {"state_confirmed": True}

    broker.set_mqtt_command_handler(handler)
    started_at = time.monotonic()
    await asyncio.gather(send(broker, "a"), send(broker, "b"))

    results = broker._mqtt_client.results
    assert sorted(result["request_id"] for _, result in results) == ["a", "b"]
    assert all(sent_at - started_at < 0.25 for sent_at, _ in results)
    assert order == ["a", "b"]


@pytest.mark.asyncio
async def test_time_before_the_event_loop_counts(broker):
    async def handler(_):
        await asyncio.sleep(0.06)
        return {"state_confirmed": True}

    broker.set_mqtt_command_handler(handler)
    await send(broker, received_at=time.monotonic() - 0.09)

    assert broker._mqtt_client.results[0][1]["confirmation_reason"] == "deadline_reached"


@pytest.mark.asyncio
async def test_failure_before_the_deadline_is_still_a_failure(broker):
    async def handler(_):
        raise RuntimeError("bug")

    broker.set_mqtt_command_handler(handler)
    await send(broker)

    [(_, result)] = broker._mqtt_client.results
    assert result["ok"] is False
    assert result["error_envelope"]["code"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [True, False])
async def test_a_failure_after_the_early_answer_is_told(broker, raises):
    async def handler(_):
        await asyncio.sleep(0.2)
        if raises:
            raise RuntimeError("late")
        return {"ok": False, "state_confirmed": False, "reason": "state_not_confirmed"}

    broker.set_mqtt_command_handler(handler)
    await send(broker)

    (_, early), (_, late) = broker._mqtt_client.results
    assert (early["ok"], early["confirmation_reason"], "late" in early) == (True, "deadline_reached", False)
    assert (late["ok"], late["request_id"], late["late"]) == (False, "r1", True)
    assert late["error_envelope"]["code"] == "failed"


@pytest.mark.asyncio
async def test_a_late_failure_without_an_id_is_not_sent(broker):
    """Older firmware gives a result without an id to its only open command, which may be another one."""

    async def handler(_):
        await asyncio.sleep(0.2)
        raise RuntimeError("late")

    broker.set_mqtt_command_handler(handler)
    await broker._handle_mqtt_message("rotary/knob/command", '{"type":"next"}')

    assert len(broker._mqtt_client.results) == 1


@pytest.mark.asyncio
async def test_an_old_knob_gets_one_failure_without_the_late_mark(broker):
    broker.last_mqtt_availability = OLD_KNOB

    async def handler(_):
        await asyncio.sleep(0.2)
        raise RuntimeError("late")

    broker.set_mqtt_command_handler(handler)
    await send(broker)

    [(_, result)] = broker._mqtt_client.results
    assert (result["ok"], "late" in result) == (False, False)


OLD_KNOB = {"online": True, "device": "m5-stopwatch", "reason": "heartbeat", "uptime_ms": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("availability", [OLD_KNOB, None, {"value": "garbage"}])
async def test_old_knob_gets_only_the_final_answer(broker, availability):
    """Replays a confirmation after 4.6 s: past our deadline, but before the knob gives up at 5 s."""
    scale = broker_module.COMMAND_RESULT_DEADLINE_SECONDS / 3.8
    broker.last_mqtt_availability = availability

    async def handler(_):
        await asyncio.sleep(4.6 * scale)
        return {"state_confirmed": True, "phase": "confirmed"}

    broker.set_mqtt_command_handler(handler)
    await send(broker)

    [(_, result)] = broker._mqtt_client.results
    # The knob shows OK only for ok:true without state_confirmed:false.
    assert result["ok"] is True
    assert result["state_confirmed"] is True
    assert result["phase"] == "confirmed"


@pytest.mark.asyncio
async def test_a_combined_start_is_answered_early_for_any_knob(broker):
    broker.last_mqtt_availability = OLD_KNOB

    async def handler(_):
        await asyncio.sleep(0.15)
        return {"state_confirmed": True}

    broker.set_mqtt_command_handler(handler)
    await broker._handle_mqtt_message(
        "rotary/knob/command", '{"type":"select_source","request_id":"r1","transfer":true}'
    )

    [(_, result)] = broker._mqtt_client.results
    assert result["confirmation_reason"] == "deadline_reached"


@pytest.mark.asyncio
async def test_another_command_cannot_mark_this_one_as_accepted(broker):
    """A REST command runs outside of the MQTT path, also while an MQTT command is waiting."""

    async def handler(_):
        await asyncio.sleep(0.2)
        return {"state_confirmed": True}

    async def rest_command():
        await asyncio.sleep(0.03)
        broker.mark_mqtt_command_accepted()

    broker.set_mqtt_command_handler(handler)
    await asyncio.gather(send(broker), rest_command())

    assert broker._mqtt_client.results[0][1]["phase"] == "pending"
