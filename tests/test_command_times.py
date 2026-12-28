"""How long commands take, step by step, and what counts as a failed request."""

import asyncio

import httpx
import pytest

from app import telemetry as figures
from app.routes_system import health
from slow_spotify import Bridge, SlowSpotify


@pytest.fixture
async def made(monkeypatch):
    times = figures.CommandTimes()
    monkeypatch.setattr("app.broker.command_times", times)
    monkeypatch.setattr("app.routes_system.command_times", times)
    monkeypatch.setattr(figures.telemetry, "_events", type(figures.telemetry._events)(maxlen=1000))
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.05))
    bridge.times = times
    await bridge.start()
    return bridge


def test_percentiles():
    assert figures.percentile([], 0.5) is None
    assert figures.percentile([7], 0.95) == 7
    values = list(range(100, 0, -1))
    assert (figures.percentile(values, 0.5), figures.percentile(values, 0.95)) == (50, 95)


async def test_a_command_is_timed_step_by_step(made):
    await made.press(("volume_set", {"volume_percent": 41}))
    row = made.times.summary()["volume_set"]
    assert row["count"] == 1
    assert row["turn"]["p50_ms"] < row["sent"]["p50_ms"] + 1 < 40
    assert 45 <= row["spotify"]["p50_ms"] < 200
    assert row["spotify"]["p50_ms"] <= row["confirmed"]["p50_ms"] <= row["answered"]["p50_ms"]
    assert (await health())["command_times"] == made.times.summary()


async def test_waiting_behind_another_command_shows(made):
    await asyncio.gather(made.press(("volume_set", {"volume_percent": 41})), made.press(("pause", {})))
    summary = made.times.summary()
    assert summary["volume_set"]["turn"]["p50_ms"] < 20 < summary["pause"]["turn"]["p50_ms"]


async def test_a_command_that_spotify_refuses_has_no_time_for_spotify(made):
    real = made.spotify.act
    made.spotify.act = lambda path, request: (
        httpx.Response(403, json={}) if path == "/me/player/volume" else real(path, request)
    )
    await made.press(("volume_set", {"volume_percent": 41}))
    row = made.times.summary()["volume_set"]
    assert "sent" in row and "answered" in row
    assert "confirmed" not in row and "spotify" not in row


async def test_the_same_command_again_is_not_counted(made):
    for _ in range(2):
        await made.send("volume_set", request_id="same", volume_percent=41)
    assert made.times.summary()["volume_set"]["count"] == 1


async def test_a_cancelled_request_is_no_error(made):
    asking = asyncio.ensure_future(made.client.playback_state())
    await asyncio.sleep(0.01)
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    row = figures.telemetry.snapshot()["periods"]["1h"]["spotify_api_requests"]
    assert (row["errors"], row["cancelled"]) == (0, 1)
    assert row["by_type"]["GET /me/player"]["last_status"] == "cancelled"
