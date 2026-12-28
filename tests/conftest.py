import asyncio
import os

import pytest

from app import device_targets, library_payloads, open_reads, runtime
from app.config import Settings
from app.recent_playlists import RecentPlaylists


try:
    import uvloop
except ImportError:  # Not on Windows. The dependencies install it everywhere else, so CI must have it.
    if "CI" in os.environ:
        raise
    uvloop = None


def pytest_asyncio_loop_factories(config, item):
    """uvicorn runs the bridge on uvloop, where processes and pipes behave differently."""
    loops = {"asyncio": asyncio.new_event_loop}
    if uvloop is not None and item.path.stem in ("test_cover_process", "test_cover_pictures"):
        loops["uvloop"] = uvloop.new_event_loop
    return loops


@pytest.fixture(autouse=True)
def no_song_pictures(monkeypatch):
    """Songs in the tests have invented covers, and preparing them would go to the network."""
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", False)


@pytest.fixture(autouse=True)
def nobody_read_before(monkeypatch):
    monkeypatch.setattr(open_reads, "open_reads", open_reads.OpenReads())
    monkeypatch.setattr(device_targets, "cached_devices_at", None)


@pytest.fixture(autouse=True)
def no_recent_playlists(monkeypatch, tmp_path):
    """Nothing played before a test, and the file goes to a folder of its own."""
    settings = Settings(DATA_PATH=str(tmp_path / "state.json"), _env_file=None)
    monkeypatch.setattr(runtime, "recent_playlists", RecentPlaylists(settings))
    monkeypatch.setattr(library_payloads, "read_playlists", library_payloads.ReadPlaylists())
    monkeypatch.setattr(library_payloads, "playlist_uris", [])
