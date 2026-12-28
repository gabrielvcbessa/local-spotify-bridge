"""Work that takes long must not hold up the commands."""

import asyncio
import threading
import time
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from app import artwork, routes_system, runtime
from app.art import ArtOptions
from app.main import app
from app.telemetry import BridgeTelemetry


def cover() -> bytes:
    output = BytesIO()
    Image.new("RGB", (640, 640), (200, 40, 40)).save(output, format="JPEG")
    return output.getvalue()


@pytest.fixture
def old_covers(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.art_cache, "_root", tmp_path)
    monkeypatch.setattr(runtime.art_cache, "_memory", {})
    monkeypatch.setattr(artwork, "rgb565_asked_at", None)
    monkeypatch.setattr(artwork, "mqtt_art_publish_key", None)
    monkeypatch.setattr(artwork, "mqtt_art_publish_task", None)
    threads = []
    real = artwork.display_ready_rgb565
    monkeypatch.setattr(
        artwork, "display_ready_rgb565", lambda *args: threads.append(threading.current_thread()) or real(*args)
    )

    async def fetch_image(_url):
        return cover()

    return SimpleNamespace(client=SimpleNamespace(fetch_image=fetch_image), threads=threads)


STATE = SimpleNamespace(
    album_art_id="one", knob_art_version=None, album_art_url="https://i.scdn.co/image/one", next_track=None, previous_track=None
)


async def test_nobody_asks_for_old_covers_so_none_are_made(old_covers):
    artwork.schedule_mqtt_art_publish(old_covers.client, STATE, ArtOptions(size=64))
    assert artwork.mqtt_art_publish_task is None


async def test_after_a_request_the_next_covers_are_made_ahead(old_covers):
    transport = httpx.ASGITransport(app=app)
    app.dependency_overrides[runtime.spotify_client] = lambda: old_covers.client
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as http:
            answer = await http.get("/v1/art/two.rgb565?size=64")
    finally:
        app.dependency_overrides.clear()
    assert (answer.status_code, len(answer.content)) == (200, 64 * 64 * 2)
    artwork.schedule_mqtt_art_publish(old_covers.client, STATE, ArtOptions(size=64))
    await artwork.mqtt_art_publish_task
    assert runtime.art_cache.get("one", ArtOptions(size=64)) is not None
    assert len(old_covers.threads) == 2 and threading.main_thread() not in old_covers.threads


async def test_the_debug_figures_are_counted_in_a_thread(monkeypatch):
    seen = []
    monkeypatch.setattr(
        routes_system.telemetry, "snapshot", lambda **_: seen.append(threading.current_thread()) or time.sleep(0.2) or {}
    )
    asking = asyncio.ensure_future(routes_system.debug_requests(limit=1))
    await asyncio.sleep(0.05)
    assert not asking.done()  # The loop went on meanwhile.
    await asking
    assert seen[0] is not threading.main_thread()


def test_songs_share_a_row_and_details_stay_short():
    recorder = BridgeTelemetry()
    for letter in "ab":
        recorder.record_spotify_api(
            method="GET", path=f"/tracks/{letter * 22}", status_code=200, latency_ms=10, wait_seconds=0, retry_after=None,
            detail="x" * 5000,
        )
    answer = recorder.snapshot()
    assert list(answer["periods"]["1h"]["spotify_api_requests"]["by_type"]) == ["GET /tracks/{id}"]
    assert answer["recent"][0]["target"] == "/tracks/" + "b" * 22
    assert len(answer["recent"][0]["detail"]) < 350


def test_every_period_contains_the_shorter_ones(monkeypatch):
    recorder = BridgeTelemetry()
    now = time.time()
    for hours in (30, 5, 2, 0.5):
        monkeypatch.setattr("app.telemetry.time", lambda hours=hours: now - hours * 3600)
        recorder.record_spotify_api(method="GET", path="/me", status_code=200, latency_ms=hours, wait_seconds=0, retry_after=None)
    monkeypatch.setattr("app.telemetry.time", lambda: now)
    periods = recorder.snapshot()["periods"]
    assert {label: period["total_events"] for label, period in periods.items()} == {
        "1h": 1, "3h": 2, "6h": 3, "12h": 3, "1d": 3, "3d": 4, "7d": 4,
    }
    assert periods["3h"]["spotify_api_requests"]["by_type"]["GET /me"]["avg_latency_ms"] == 1.25
