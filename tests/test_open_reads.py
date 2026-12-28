"""Reads without a key must not use up what Spotify allows."""

import pytest
from fastapi.testclient import TestClient

from app import device_targets, library_payloads, open_reads, runtime
from app.main import app

KEY = "a-long-key"


class Spotify:
    spotify_configured = True

    def __init__(self):
        self.asked = 0

    async def devices(self):
        self.asked += 1
        return {"devices": [{"id": "one", "name": "Speaker", "is_active": True}]}

    async def playlists(self, limit, offset):
        self.asked += 1
        return {"items": [], "total": 0}

    async def current_playback(self):
        self.asked += 1
        return None


@pytest.fixture
def spotify(monkeypatch):
    client = Spotify()
    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(device_targets, "cached_devices", None)
    app.dependency_overrides[runtime.spotify_client] = lambda: client
    monkeypatch.setattr("app.security.get_settings", lambda: type("S", (), {"bridge_api_key": KEY})())
    yield client
    app.dependency_overrides.clear()


def read(path, times, **headers):
    http = TestClient(app)
    return [http.get(path, headers=headers) for _ in range(times)]


@pytest.mark.parametrize("path", ["/v1/devices", "/v1/state?refresh=true", "/v1/knob/devices"])
def test_above_the_limit_the_answer_comes_from_memory(spotify, path):
    answers = read(path, 60)
    assert {answer.status_code for answer in answers} == {200}
    assert spotify.asked <= open_reads.AT_ONCE + 1


def test_what_only_spotify_has_is_refused_above_the_limit(spotify):
    answers = read("/v1/playlists", 60)
    assert [answer.status_code for answer in answers[:20]] == [200] * 20
    assert answers[-1].status_code == 429 and int(answers[-1].headers["Retry-After"]) in (1, 2)
    assert spotify.asked <= 21


def test_the_key_lifts_the_limit(spotify):
    assert {answer.status_code for answer in read("/v1/playlists", 40, **{"X-API-Key": KEY})} == {200}
    read("/v1/playlists", 30)
    wrong = read("/v1/playlists", 1, **{"X-API-Key": "wrong"})[0]
    assert wrong.status_code == 429


def test_the_knob_gets_its_lists_from_memory_all_the_same(spotify):
    assert read("/v1/knob/library/playlists", 1)[0].status_code == 200
    read("/v1/playlists", 40)
    asked = spotify.asked
    assert {answer.status_code for answer in read("/v1/knob/library/playlists", 30)} == {200}
    assert spotify.asked == asked


def test_the_limit_fills_up_again():
    now = [0.0]
    reads = open_reads.OpenReads(clock=lambda: now[0])
    assert [reads.take() for _ in range(20)] == [0.0] * 20
    assert reads.take() == 2.0
    now[0] = 2.0
    assert reads.take() == 0.0
    assert reads.take() == 2.0
    now[0] = 3600
    assert [reads.take() for _ in range(21)].count(0.0) == 20


async def test_a_failed_renewal_waits_before_the_next(monkeypatch):
    monkeypatch.setattr(runtime.broker, "mark_spotify_error", lambda _exc: None)
    tried = []

    async def fail():
        tried.append(1)
        raise RuntimeError("no")

    for _ in range(3):
        library_payloads.renew("totals", fail)
        for task in list(runtime.broker._background_tasks):
            await task
    assert len(tried) == 1
