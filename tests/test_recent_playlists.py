"""The playlists that played last are at the top of the list, and rows never move under a finger."""

import json
from datetime import UTC, datetime

import pytest

from app import command_flow, library_payloads, runtime
from app.config import Settings
from app.models import PlaybackSnapshot
from app.recent_playlists import RecentPlaylists


NOON = datetime(2026, 3, 10, 12, tzinfo=UTC).timestamp()
HOUR = 3600
NAMES = list("abcdefgh")


def uri(name):
    return f"spotify:playlist:{name}"


def heard(name, *, playing=True, song="s", room="Kitchen", context=True):
    raw = {"context": {"type": "playlist", "uri": uri(name)} if context else None}
    return PlaybackSnapshot(is_playing=playing, item_uri=f"spotify:track:{song}", device_id=room.lower(), device_name=room, raw=raw)


class Library:
    def __init__(self, names=NAMES):
        self.items = [{"id": name, "uri": uri(name), "name": f"List {name}", "tracks": {"total": 1}} for name in names]
        self.reads = 0

    async def playlists(self, *, limit, offset):
        self.reads += 1
        return {"items": self.items[offset : offset + limit], "total": len(self.items), "next": None}


@pytest.fixture
def clock():
    return [NOON]


@pytest.fixture
def recent(monkeypatch, tmp_path, clock):
    settings = Settings(DATA_PATH=str(tmp_path / "state.json"), TIME_ZONE="UTC", _env_file=None)

    def restart():
        store = RecentPlaylists(settings, clock=lambda: clock[0])
        monkeypatch.setattr(runtime, "recent_playlists", store)
        return store

    restart()
    return restart


@pytest.fixture
def library(monkeypatch, recent):
    client = Library()
    monkeypatch.setattr(runtime, "spotify", client)
    return client


@pytest.fixture
def knob(monkeypatch):
    monkeypatch.setattr(runtime.broker, "_knob_used_since_availability", False)

    def says(**fields):
        monkeypatch.setattr(runtime.broker, "last_mqtt_availability", {"online": True} | fields if fields else None)

    says()
    return says


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def publish(key, payload, *, force=False):
        messages.append((key, payload))

    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", publish)
    return messages


def play(*names, **options):
    for name in names:
        runtime.recent_playlists.observe(heard(name, **options))


async def listed(library, **options):
    payload = await library_payloads.build_full_playlists_payload(library, **options)
    return "".join(item["id"] for item in payload["items"]), {item["id"]: item["recent"] for item in payload["items"] if "recent" in item}


async def test_the_playing_one_then_two_then_the_rest(library, knob):
    assert await listed(library) == ("abcdefgh", {})
    play("e")
    assert await listed(library) == ("eabcdfgh", {})
    play("b", "g", "d")
    assert await listed(library) == ("dgbacefh", {"g": "before", "b": "today"})
    assert library_payloads.playlist_uris[:3] == [uri("d"), uri("g"), uri("b")]
    play("g")
    assert await listed(library) == ("gdbacefh", {"d": "before", "b": "today"})


async def test_windows_and_slots_follow_the_new_order(library, knob):
    play("h", "g")
    payload = await library_payloads.build_full_playlists_payload(library, offset=6, limit=6)
    assert [(item["slot"], item["id"]) for item in payload["items"]] == [(6, "e"), (7, "f")]
    assert payload["total"] == 8


async def test_without_music_the_last_two_are_first(library, knob):
    play("e", "c")
    runtime.recent_playlists.observe(None)
    assert await listed(library) == ("ceabdfgh", {"c": "before", "e": "today"})


async def test_a_paused_playlist_stays_first_but_is_not_heard_again(library, knob, clock):
    play("e", "c")
    clock[0] += HOUR
    play("e", playing=False)
    assert (await listed(library))[0] == "ecabdfgh"
    assert runtime.recent_playlists.last == uri("c")


async def test_a_missing_context_of_the_same_song_changes_nothing(library, knob):
    play("b", "d")
    play("d", context=False)
    assert await listed(library) == ("dbacefgh", {"b": "before"})
    play("d", context=False, song="another")
    assert await listed(library) == ("dbacefgh", {"d": "before", "b": "today"})


async def test_playlists_outside_of_the_library_are_left_out(library, knob):
    play("b", "radio", "c")
    assert await listed(library) == ("cbadefgh", {"b": "before"})


@pytest.mark.parametrize(
    "hours, marks",
    [(1, {"b": "before", "a": "today"}), (13, {"b": "yesterday", "a": "yesterday"}), (40, {"b": "earlier", "a": "earlier"})],
)
async def test_the_words_for_the_time(library, knob, clock, hours, marks):
    play("a", "b")
    clock[0] += hours * HOUR
    play("c")
    assert (await listed(library))[1] == marks


async def test_the_day_changes_in_the_zone_of_the_house(monkeypatch, tmp_path):
    now = [datetime(2026, 3, 10, 2, tzinfo=UTC).timestamp()]
    settings = Settings(DATA_PATH=str(tmp_path / "s.json"), TIME_ZONE="America/New_York", _env_file=None)
    store = RecentPlaylists(settings, clock=lambda: now[0])
    store.observe(heard("a"))
    store.observe(None)
    now[0] += HOUR
    assert store.before([uri("a")]) == {uri("a"): "before"}
    now[0] += 2 * HOUR
    assert store.before([uri("a")]) == {uri("a"): "yesterday"}


async def test_everything_outlives_a_restart(library, knob, recent, tmp_path):
    play("b", "g", room="Office")
    await listed(library)
    store = recent()
    assert (store.last, store.room, store.top) == (uri("g"), {"id": "office", "name": "Office"}, [uri("g"), uri("b")])
    assert (await listed(library))[0] == "gbacdefh"
    assert [path.name for path in tmp_path.iterdir()] == ["recent-playlists.json"]


@pytest.mark.parametrize("content", ["", "[]", "{}", '{"played": [{"uri": "x"}]}', '{"played": [{"uri": "x", "at": 1e99}]}', '{"played": [], "room": "x"}', '{"played": [], "room": {"id": ["x"], "name": {}}}', "\xff"])
def test_a_damaged_file_is_like_none(recent, tmp_path, content):
    (tmp_path / "recent-playlists.json").write_text(content, encoding="latin-1")
    store = recent()
    assert (store.last, store.room) == (None, None)
    assert store.observe(heard("a"))
    assert recent().last == uri("a")


def test_a_full_disk_does_not_stop_the_music(recent, tmp_path):
    (tmp_path / "recent-playlists.tmp").mkdir()
    assert runtime.recent_playlists.observe(heard("a"))
    assert runtime.recent_playlists.last == uri("a")


def test_the_file_is_not_written_at_every_look(recent, clock, monkeypatch):
    store = runtime.recent_playlists
    writes = []
    monkeypatch.setattr(store, "_save", lambda: (writes.append(clock[0]), setattr(store, "_saved_at", clock[0])))
    for _ in range(300):
        store.observe(heard("a"))
        clock[0] += 5
    assert len(writes) == 3
    for name in range(50):
        store.observe(heard(f"x{name}"))
    assert len(store.played) == 20


async def test_rows_stand_still_while_the_present_firmware_shows_them(library, knob, sent):
    """It looks a chosen row up in the newest list."""
    knob(display="active")
    runtime.recent_playlists.top = [uri("c")]
    play("e", "b")
    await command_flow.handle_mqtt_request({"type": "library_playlists", "limit": 6})
    await library_payloads.update_order()
    lists = [payload for key, payload in sent if key == "library/playlists"]
    assert ["".join(item["id"] for item in payload["items"]) for payload in lists] == ["cabdef"]
    assert library_payloads.playlist_uris[0] == uri("c")
    knob(display="dim")
    reads = library.reads
    await library_payloads.update_order()
    await library_payloads.update_order()
    assert [key for key, _ in sent[-2:]] == ["library/playlists", "scene"]
    assert len([key for key, _ in sent if key == "library/playlists"]) == 2
    assert "".join(item["id"] for item in sent[-2][1]["items"]) == "beacdf"
    assert library.reads == reads


@pytest.mark.parametrize("says", [{}, {"battery": 5}, {"display": "active", "holds_lists": True}, {"display": "off"}])
async def test_other_firmware_gets_the_new_order_at_once(library, knob, sent, says):
    await listed(library)
    knob(**says)
    play("e")
    await library_payloads.update_order()
    assert [key for key, _ in sent] == ["library/playlists", "scene"]


async def test_a_playlist_that_is_gone_leaves_no_hole(library, knob):
    knob(display="active")
    runtime.recent_playlists.top = [uri("gone"), uri("c")]
    assert (await listed(library))[0] == "cabdefgh"


async def test_later_messages_keep_the_window_that_the_knob_asked_for(library, knob, sent):
    async def sizes(**request):
        if request:
            await command_flow.handle_mqtt_request({"request_id": "r", "type": "library_playlists"} | request)
        play("a" if runtime.recent_playlists.last == uri("b") else "b")
        await library_payloads.update_order()
        return len([payload for key, payload in sent if key == "library/playlists"][-1]["items"])

    await listed(library)
    assert await sizes() == 6
    assert await sizes(offset=0, limit=3) == 3
    assert await sizes(offset=3, limit=5) == 3
    assert await sizes(offset=0) == 8


async def test_the_broker_tells_every_state(monkeypatch, recent):
    from app.broker import ConnectionBroker

    broker = ConnectionBroker(Settings(_env_file=None))
    broker.set_playback_observer(runtime.recent_playlists.observe)
    await broker.publish_if_changed(heard("a"))
    await broker.publish_if_changed(heard("b"))  # The same song, so nothing is sent.
    assert runtime.recent_playlists.last == uri("b")

    def fault(_state):
        raise RuntimeError

    broker.set_playback_observer(fault)
    assert await broker.publish_if_changed(None)


async def test_the_whole_list_fits_the_packet_of_the_knob(monkeypatch, knob):
    names = [f"{number:022d}" for number in range(60)]
    library = Library(names)
    for item in library.items:
        item |= {"name": "Coração à época de verão", "images": [{"url": "https://i.scdn.co/image/" + "a" * 40}], "owner": {"display_name": "x" * 20}}
    play(*names[:3])
    payload = await library_payloads.build_full_playlists_payload(library)
    size = len(json.dumps(payload))
    assert size < 32 * 1024, size
