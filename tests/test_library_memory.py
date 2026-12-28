"""The list of playlists comes from memory at once, and is read again after the answer."""

import json

import httpx
import pytest

from app import command_flow, library_payloads
from slow_spotify import Bridge, SlowSpotify

LISTS, SAVED, RECENT = "/me/playlists", "/me/tracks", "/me/player/recently-played"


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify())
    bridge.names = ["One", "Two"]
    real = bridge.spotify.act

    def act(path, request):
        if path == LISTS:
            items = [{"id": name, "uri": f"spotify:playlist:{name}", "name": name, "tracks": {"total": 3}} for name in bridge.names]
            return httpx.Response(200, json={"items": items, "total": len(items), "next": None})
        if path == SAVED:
            return httpx.Response(200, json={"items": [], "total": 7})
        if path == RECENT:
            return httpx.Response(200, json={"items": [{}]})
        return real(path, request)

    bridge.spotify.act = act
    bridge.broker.set_mqtt_request_handler(command_flow.handle_mqtt_request)
    bridge.broker.last_mqtt_availability["holds_lists"] = True
    await bridge.start()
    return bridge


async def ask(made, kind, request_id, **fields):
    """Returns the paths asked before the answer, and those after it."""
    made.spotify.asked.clear()
    made.mqtt.sent.clear()
    await made.broker._handle_mqtt_message("rotary/knob/request", json.dumps({"type": kind, "request_id": request_id} | fields))
    before = made.spotify.paths()
    for task in list(made.broker._background_tasks):
        await task
    return before, made.spotify.paths()[len(before):]


def titles(made):
    lists = [message for _, topic, message in made.mqtt.sent if topic == "playlists"]
    return [[item["title"] for item in message["items"]] for message in lists]


async def test_the_second_time_nothing_is_asked(made):
    assert await ask(made, "library_playlists", "1") == ([LISTS], [])
    assert await ask(made, "library_playlists", "2") == ([], [])
    result = [message for _, topic, message in made.mqtt.sent if topic == "request_result"][-1]
    assert result["ok"] is True


async def test_a_new_playlist_comes_right_after_the_answer(made):
    await ask(made, "library_playlists", "1")
    made.names.append("Three")
    library_payloads.read_playlists.read_at -= library_payloads.PLAYLISTS_FRESH_SECONDS + 1
    assert await ask(made, "library_playlists", "2") == ([], [LISTS])
    assert titles(made)[-1] == ["One", "Two", "Three"]


async def test_the_same_list_is_not_sent_again(made):
    await ask(made, "library_playlists", "1")
    library_payloads.read_playlists.read_at -= library_payloads.PLAYLISTS_FRESH_SECONDS + 1
    await ask(made, "library_playlists", "2")
    assert titles(made) == []


async def test_a_failed_reading_keeps_the_known_list(made):
    await ask(made, "library_playlists", "1")
    library_payloads.read_playlists.read_at -= library_payloads.PLAYLISTS_FRESH_SECONDS + 1
    made.spotify.failures[LISTS] = [500]
    await ask(made, "library_playlists", "2")
    assert [item["name"] for item in library_payloads.read_playlists.items] == ["One", "Two"]
    assert not library_payloads.read_playlists.renewing


async def test_firmware_without_its_own_copy_gets_a_new_list_first(made):
    await ask(made, "library_playlists", "1")
    del made.broker.last_mqtt_availability["holds_lists"]
    assert await ask(made, "library_playlists", "2") == ([LISTS], [])


async def test_the_totals_come_from_memory_too(made):
    before, after = await ask(made, "library_root", "1")
    assert (sorted(before), after) == (sorted([LISTS, SAVED, RECENT]), [])
    root = [message for _, topic, message in made.mqtt.sent if topic == "root"][-1]
    assert [page["total"] for page in root["pages"]] == [2, 7, 1, 1]
    await ask(made, "library_playlists", "2")
    assert await ask(made, "library_root", "3") == ([], [])
    library_payloads.read_playlists.totals_at -= library_payloads.TOTALS_FRESH_SECONDS + 1
    before, after = await ask(made, "library_root", "4")
    assert (before, sorted(after)) == ([], sorted([SAVED, RECENT]))
