import asyncio
import json
import time

import pytest

from app import background, runtime
from app.broker import ConnectionBroker, PeriodicPoller, StatePoller
from app.config import Settings
from app.models import PlaybackSnapshot


PLAYING = PlaybackSnapshot(is_playing=True, title="Song", progress_ms=1_000, duration_ms=600_000)
PAUSED = PlaybackSnapshot(is_playing=False, title="Song")


def make_broker() -> ConnectionBroker:
    return ConnectionBroker(Settings(MQTT_ENABLED=True, _env_file=None))


async def report(broker: ConnectionBroker, **fields) -> None:
    await broker._handle_mqtt_message("rotary/knob/availability", json.dumps({"online": True, **fields}))


def make_poller(broker: ConnectionBroker, *, base: float = 5, quiet: float = 60, off: float = 15, **options) -> StatePoller:
    async def fetch():
        return broker.current_state

    return StatePoller(
        options.pop("fetch", fetch),
        broker,
        base,
        idle_interval_seconds=300,
        active_strategy=lambda: broker.has_active_consumers(ttl_seconds=120),
        track_end_refresh_padding_seconds=1,
        display_strategy=broker.viewer_display_state,
        quiet_max_interval_seconds=quiet,
        display_off_interval_seconds=off,
        **options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "display", "expected"),
    [
        (PLAYING, "active", 5),
        (PLAYING, "dim", 5),
        (PLAYING, "off", 15),
        (PAUSED, "active", 5),
        (None, "active", 5),
    ],
)
async def test_poll_interval_follows_playback_and_display(state, display, expected):
    broker = make_broker()
    broker.current_state = state
    await report(broker, display=display)

    poller = make_poller(broker)
    for _ in range(5):
        poller._note_poll_finished()

    assert poller._next_interval_seconds() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("display", ["dim", "off"])
@pytest.mark.parametrize("state", [PAUSED, None])
async def test_quiet_polling_backs_off_step_by_step(display, state):
    broker = make_broker()
    broker.current_state = state
    await report(broker, display=display)
    poller = make_poller(broker)

    intervals = []
    for _ in range(6):
        poller._note_poll_finished()
        intervals.append(poller._next_interval_seconds())

    assert intervals == [10, 20, 40, 60, 60, 60]

    await report(broker, display="active")
    assert poller._next_interval_seconds() == 5


@pytest.mark.asyncio
async def test_old_knob_without_display_field_keeps_todays_polling():
    broker = make_broker()
    broker.current_state = PAUSED
    await report(broker, device="m5-stopwatch", reason="heartbeat", uptime_ms=1)
    poller = make_poller(broker)
    for _ in range(5):
        poller._note_poll_finished()

    assert broker.knob_display_state() == "active"
    assert poller._next_interval_seconds() == 5


@pytest.mark.asyncio
async def test_track_end_is_checked_while_the_display_is_off():
    broker = make_broker()
    broker.current_state = PLAYING.model_copy(update={"progress_ms": 593_000})
    await report(broker, display="off")

    assert make_poller(broker)._next_interval_seconds() == 8


@pytest.mark.asyncio
async def test_no_consumer_still_means_idle_polling():
    broker = make_broker()
    broker.current_state = PLAYING
    await broker._handle_mqtt_message("rotary/knob/availability", '{"online":false}')

    assert broker.knob_display_state() == "off"
    assert make_poller(broker)._next_interval_seconds() == 300


@pytest.mark.asyncio
async def test_websocket_viewer_counts_as_an_active_display():
    broker = make_broker()
    await report(broker, display="off")
    broker._websockets.add(object())

    assert broker.viewer_display_state() == "active"


@pytest.mark.asyncio
async def test_change_to_active_triggers_one_immediate_check():
    broker = make_broker()
    calls = []
    broker.set_display_active_handler(lambda: calls.append(True))

    await report(broker)
    await report(broker, display="active")
    assert calls == []

    await report(broker, display="dim")
    await report(broker, display="off")
    assert calls == []

    await report(broker, display="active")
    await report(broker, display="active")
    assert calls == [True]

    await broker._handle_mqtt_message("rotary/knob/availability", '{"online":false}')
    await report(broker)
    assert calls == [True, True]


async def run_quiet_poller(broker, *, strategy=None, base=0.05):
    polls: list[float] = []

    async def fetch():
        polls.append(time.monotonic())
        return broker.current_state

    poller = make_poller(
        broker, base=base, quiet=50, off=50, fetch=fetch, interval_strategy=strategy, activity_check_seconds=0.01
    )
    broker.set_display_active_handler(poller.request_immediate_check)
    poller._quiet_polls = 15
    poller.start()
    await asyncio.sleep(0.1)
    assert len(polls) == 1
    assert poller.next_check_in_seconds() > 40
    return poller, polls


@pytest.mark.asyncio
async def test_waking_the_display_cuts_a_long_wait_short():
    broker = make_broker()
    await report(broker, display="off")
    poller, polls = await run_quiet_poller(broker)
    try:
        await report(broker, display="active")
        await asyncio.sleep(0.03)
        assert len(polls) >= 2
    finally:
        await poller.stop()


@pytest.mark.asyncio
async def test_waking_the_display_respects_the_rate_limit_backoff():
    broker = make_broker()
    await report(broker, display="off")
    poller, polls = await run_quiet_poller(broker, strategy=lambda interval: 45)
    try:
        await report(broker, display="active")
        await asyncio.sleep(0.1)
        assert len(polls) == 1
    finally:
        await poller.stop()


@pytest.mark.asyncio
async def test_playback_started_by_a_command_ends_the_quiet_wait():
    broker = make_broker()
    await report(broker, display="dim")
    poller, polls = await run_quiet_poller(broker)
    try:
        await broker.publish_if_changed(PLAYING)
        await asyncio.sleep(0.12)
        assert len(polls) >= 2
    finally:
        await poller.stop()


@pytest.mark.asyncio
async def test_devices_poller_backs_off_and_recovers_with_the_display():
    display = "active"

    async def task():
        return None

    poller = PeriodicPoller(
        task,
        30,
        idle_interval_seconds=300,
        active_strategy=lambda: True,
        display_strategy=lambda: display,
        quiet_max_interval_seconds=300,
    )
    poller._note_poll_finished()
    assert poller._next_interval_seconds() == 30

    display = "dim"
    intervals = []
    for _ in range(5):
        poller._note_poll_finished()
        intervals.append(poller._next_interval_seconds())
    assert intervals == [60, 120, 240, 300, 300]

    display = "active"
    assert poller._next_interval_seconds() == 30


def test_an_hour_of_silence_costs_far_fewer_requests():
    """Replays the measured hour: 680 playback and 119 device requests with nothing playing."""

    def requests_per_hour(poller) -> int:
        elapsed, count = 0.0, 0
        while elapsed < 3600:
            count += 1
            poller._note_poll_finished()
            elapsed += poller._next_interval_seconds()
        return count

    broker = make_broker()
    broker.last_mqtt_availability = {"online": True, "display": "off"}
    broker.mark_mqtt_activity(source="availability", payload=broker.last_mqtt_availability)
    devices = PeriodicPoller(
        None, 30, display_strategy=broker.viewer_display_state, quiet_max_interval_seconds=300
    )

    assert requests_per_hour(make_poller(broker)) <= 64
    assert requests_per_hour(devices) <= 16


def test_main_wires_the_display_into_both_pollers():
    assert runtime.broker._display_active_handler == background.poller.request_immediate_check
    for poller, maximum in ((background.poller, 60), (background.devices_poller, 300)):
        assert poller._display_strategy == runtime.broker.viewer_display_state
        assert poller._quiet_max_interval_seconds == maximum
    assert background.poller._display_off_interval_seconds == 15
    assert background.library_poller._display_strategy is None


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["command", "request"])
@pytest.mark.parametrize("display", ["dim", "off"])
async def test_knob_activity_replaces_a_lost_display_message(topic, display):
    broker = make_broker()
    broker.current_state = PAUSED
    await report(broker, display=display)
    poller, polls = await run_quiet_poller(broker)
    try:
        await broker._handle_mqtt_message(f"rotary/knob/{topic}", '{"type":"x"}')
        assert broker.knob_display_state() == "active"
        await asyncio.sleep(0.03)
        assert len(polls) >= 2
    finally:
        await poller.stop()

    # The next message about the display is newer again.
    await report(broker, display=display)
    assert broker.knob_display_state() == display


@pytest.mark.asyncio
async def test_activity_wakes_the_poller_only_once():
    broker = make_broker()
    calls = []
    broker.set_display_active_handler(lambda: calls.append(True))
    await report(broker, display="off")

    await broker._handle_mqtt_message("rotary/knob/request", '{"type":"x"}')
    await broker._handle_mqtt_message("rotary/knob/command", '{"type":"x"}')

    assert calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("display", ["dim", "off"])
@pytest.mark.parametrize(
    ("request_type", "request_id", "expected"),
    [
        ("refresh", "stopwatch-reconcile-ab12-101", None),
        ("refresh", "stopwatch-boot-refresh-ab12-102", None),
        ("library_root", "stopwatch-library-root-ab12-103", None),
        ("refresh", "stopwatch-wake-ab12-104", "active"),
        ("refresh", "stopwatch-refresh-ab12-105", "active"),
        ("devices", "stopwatch-devices-ab12-106", "active"),
        ("library_page", None, "active"),
    ],
)
async def test_requests_the_knob_sends_by_itself_do_not_speed_up_polling(display, request_type, request_id, expected):
    broker = make_broker()
    calls = []
    broker.set_display_active_handler(lambda: calls.append(True))
    await report(broker, display=display)

    await broker._handle_mqtt_message(
        "rotary/knob/request", json.dumps({"type": request_type, "request_id": request_id})
    )

    assert broker.knob_display_state() == (expected or display)
    assert calls == ([True] if expected else [])


@pytest.mark.asyncio
async def test_a_background_request_does_not_end_the_effect_of_a_command():
    broker = make_broker()
    await report(broker, display="off")
    await broker._handle_mqtt_message("rotary/knob/command", '{"type":"next"}')
    await broker._handle_mqtt_message(
        "rotary/knob/request", '{"type":"refresh","request_id":"stopwatch-reconcile-ab12-1"}'
    )
    assert broker.knob_display_state() == "active"


@pytest.mark.asyncio
async def test_any_message_after_offline_still_means_the_old_speed():
    broker = make_broker()
    await broker._handle_mqtt_message("rotary/knob/availability", '{"online":false}')
    await broker._handle_mqtt_message(
        "rotary/knob/request", '{"type":"refresh","request_id":"stopwatch-reconcile-ab12-1"}'
    )
    assert broker.knob_display_state() == "active"
