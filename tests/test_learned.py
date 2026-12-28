"""What the bridge learned outlives a restart, and never does harm."""

import json

import pytest

from app import learned
from app.context_cache import PlaylistNameCache
from app.context_starts import ContextStarts
from app.editions import Editions
from app.learned import Learned
from slow_spotify import Bridge, SlowSpotify
from test_play_history import LIST

DAY = 24 * 3600


def song(name):
    return {"id": name, "uri": f"spotify:track:{name}", "title": name.upper(), "artists": ["Artist"]}


class Kept:
    def __init__(self, folder, now=1_000_000.0):
        self.now = now
        self.editions, self.starts, self.names = Editions(), ContextStarts(clock=lambda: 5.0), PlaylistNameCache()
        self.learned = Learned(str(folder / "state.json"), self.editions, self.starts, self.names, clock=lambda: self.now)
        self.path = folder / "learned.json"

    async def fill(self, monkeypatch):
        monkeypatch.setattr("time.time", lambda: self.now)
        self.editions.learn("old", song("live"))
        self.starts.read(LIST, [song("a"), song("b")])

        async def name(_):
            return "Morning"

        await self.names.resolve_once("p1", name)


async def test_everything_is_there_after_a_restart(tmp_path, monkeypatch):
    before = Kept(tmp_path)
    await before.fill(monkeypatch)
    assert await before.learned.save() is True
    assert await before.learned.save() is False  # Nothing new.

    after = Kept(tmp_path, before.now + 3600)
    monkeypatch.setattr("time.time", lambda: after.now)
    after.learned.load()
    assert after.editions.resolve(song("old"))["id"] == "live"
    assert [entry["id"] for entry in after.starts.songs(LIST)] == ["a", "b"]
    assert after.names.get("p1") == "Morning"
    assert await after.learned.save() is False


@pytest.mark.parametrize(("days", "edition", "start"), [(2, True, False), (31, False, False)])
async def test_old_knowledge_ends(tmp_path, monkeypatch, days, edition, start):
    before = Kept(tmp_path)
    await before.fill(monkeypatch)
    await before.learned.save()
    after = Kept(tmp_path, before.now + days * DAY)
    after.learned.load()
    assert (after.editions.knows("old"), bool(after.starts.songs(LIST))) == (edition, start)


@pytest.mark.parametrize(
    "content",
    [
        b"", b"{", b"[]", b"\xff\xfe", b'{"format": 2}', b'{"format": 1, "editions": [], "starts": 3, "names": {"p": 1}}',
        b'{"format": 1, "editions": {"a": {"at": "x"}, "b": 3}, "starts": {"u": {"tracks": [1], "sure": 1, "at": 999999}}}',
    ],
)
async def test_a_damaged_file_is_left_out(tmp_path, monkeypatch, content):
    kept = Kept(tmp_path)
    kept.path.write_bytes(content)
    kept.learned.load()
    assert len(kept.editions) == 0
    assert kept.starts.songs("u") == []
    await kept.fill(monkeypatch)
    assert await kept.learned.save() is True
    assert json.loads(kept.path.read_text())["editions"]["old"]["plays"]["id"] == "live"


async def test_a_huge_file_is_left_out(tmp_path, monkeypatch):
    kept = Kept(tmp_path)
    monkeypatch.setattr(learned, "MOST_BYTES", 10)
    kept.path.write_text(json.dumps({"format": 1, "editions": {}}))
    kept.learned.load()
    assert len(kept.editions) == 0


async def test_the_file_stays_small(tmp_path, monkeypatch):
    kept = Kept(tmp_path)
    for number in range(700):
        kept.editions.learn(f"old{number}", song(f"new{number}") | {"album": "x" * 100, "album_art_url": "y" * 64})
        kept.starts.read(f"spotify:playlist:{number}", [song(name) for name in "abcd"])
    await kept.learned.save()
    assert kept.path.stat().st_size < 300_000


async def test_a_folder_that_cannot_be_written_is_no_error(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    kept = Kept(tmp_path / "file")
    await kept.fill(monkeypatch)
    assert await kept.learned.save() is False


async def test_the_song_after_the_end_is_known_after_a_restart(tmp_path, monkeypatch):
    first = Kept(tmp_path)
    first.starts.read(LIST, [song("a"), song("b")])
    await first.learned.save()

    made = Bridge(monkeypatch, SlowSpotify(songs=list("abc"), ends=(2,), repeat="context"))
    made.spotify.moves.append((0.0, 2))  # The last song.
    Learned(str(tmp_path / "state.json"), made.broker.editions, made.broker.context_starts, PlaylistNameCache(), clock=lambda: first.now).load()
    await made.start()
    state = made.broker.current_state
    assert (state.item_id, state.next_track["id"], [entry["id"] for entry in state.upcoming]) == ("c", "a", ["b"])


async def test_it_is_saved_when_the_bridge_stops(tmp_path, monkeypatch):
    kept = Kept(tmp_path)
    kept.learned.start()
    await kept.fill(monkeypatch)
    await kept.learned.stop()
    assert kept.path.exists()
