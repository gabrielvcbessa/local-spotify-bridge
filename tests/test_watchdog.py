"""A bridge that no longer works ends its process, so that Docker starts it again."""

import asyncio
import subprocess
import sys
import time

import pytest

from app import background, runtime
from app.watchdog import Watchdog


def watchdog(problem, ended, **options):
    times = {"look_seconds": 0.02, "stuck_loop_seconds": 0.4, "unhealthy_seconds": 0.2, "stop_seconds": 0.1}
    return Watchdog(
        problem, ask_to_stop=lambda: ended.append("asked"), end=lambda code: ended.append(code), **(times | options)
    )


async def test_a_healthy_bridge_goes_on():
    ended = []
    dog = watchdog(lambda: None, ended)
    dog.start()
    await asyncio.sleep(0.6)
    dog.stop()
    assert ended == []


async def test_a_short_problem_is_forgiven_and_a_long_one_is_not():
    ended, problems = [], ["stopped"]
    dog = watchdog(lambda: problems[0], ended, unhealthy_seconds=0.3)
    dog.start()
    await asyncio.sleep(0.15)
    problems[0] = None
    await asyncio.sleep(0.3)
    assert ended == []
    problems[0] = "stopped"
    await asyncio.sleep(0.7)
    dog.stop()
    assert ended == ["asked", 1]


async def test_a_bridge_that_stops_in_time_is_not_killed():
    ended = []
    dog = watchdog(lambda: "stopped", ended, stop_seconds=5)
    dog.start()
    while not ended:
        await asyncio.sleep(0.02)
    dog.stop()
    await asyncio.sleep(0.05)
    assert ended == ["asked"]


async def test_a_mistake_in_the_check_ends_nothing():
    ended = []
    dog = watchdog(lambda: 1 / 0, ended)
    dog.start()
    await asyncio.sleep(0.4)
    dog.stop()
    assert ended == []


def test_a_stuck_event_loop_ends_the_real_process():
    code = """
import asyncio, time
from app.watchdog import Watchdog
async def main():
    Watchdog(lambda: None, look_seconds=0.05, stuck_loop_seconds=0.3, stop_seconds=0.3, ask_to_stop=lambda: None).start()
    await asyncio.sleep(0.1)
    time.sleep(30)
asyncio.run(main())
"""
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert done.returncode == 1 and time.monotonic() - started < 10
    assert "event_loop_stuck" in done.stderr


@pytest.mark.parametrize(
    ("connected", "worked_before", "minutes", "expected"),
    [(False, True, 16, "mqtt_disconnected"), (False, True, 14, None), (True, True, 16, None), (False, False, 16, None)],
)
def test_a_lost_mqtt_connection_restarts_once(monkeypatch, connected, worked_before, minutes, expected):
    monkeypatch.setattr(runtime.settings, "mqtt_enabled", True)
    monkeypatch.setattr(runtime.broker, "mqtt_connected", connected)
    monkeypatch.setattr(runtime.broker, "last_mqtt_connect_at", "2026-01-01T00:00:00+00:00" if worked_before else None)
    monkeypatch.setattr(runtime.broker, "last_mqtt_disconnect_monotonic", time.monotonic() - minutes * 60)
    assert background.problem_that_a_restart_solves() == expected
