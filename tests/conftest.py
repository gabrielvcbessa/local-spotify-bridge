import pytest

from app import library_payloads, runtime
from app.config import Settings
from app.recent_playlists import RecentPlaylists


@pytest.fixture(autouse=True)
def no_song_pictures(monkeypatch):
    """Songs in the tests have invented covers, and preparing them would go to the network."""
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", False)


@pytest.fixture(autouse=True)
def no_recent_playlists(monkeypatch, tmp_path):
    """Nothing played before a test, and the file goes to a folder of its own."""
    settings = Settings(DATA_PATH=str(tmp_path / "state.json"), _env_file=None)
    monkeypatch.setattr(runtime, "recent_playlists", RecentPlaylists(settings))
    monkeypatch.setattr(library_payloads, "read_playlists", library_payloads.ReadPlaylists())
    monkeypatch.setattr(library_payloads, "playlist_uris", [])
