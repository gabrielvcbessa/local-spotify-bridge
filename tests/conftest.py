import pytest

from app import runtime


@pytest.fixture(autouse=True)
def no_song_pictures(monkeypatch):
    """Songs in the tests have invented covers, and preparing them would go to the network."""
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", False)
