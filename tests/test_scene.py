"""What the light design needs from MQTT, and that older firmware sees no difference."""

import json
from datetime import UTC, datetime

import pytest

from app import command_flow, device_targets, knob_state, library_payloads, runtime, scene
from app.broker import COMMAND_RESULT_DEADLINE_SECONDS
from app.clock import clock_payload
from app.mqtt_contract import COVER_PICTURES_FEATURE
from test_cover_pictures import ONE, TWO, song


PLAYLIST = "spotify:playlist:two"


def state(**changes):
    values = {
        "item_id": "track",
        "device_id": "speaker-1",
        "device_name": "Quiet Room",
        "repeat_state": "context",
        "raw": {"context": {"type": "playlist", "uri": PLAYLIST}},
    }
    return song(ONE, TWO).model_copy(update=values | changes)


@pytest.fixture
def published(monkeypatch):
    messages = []

    async def publish(key, payload, *, force=False):
        messages.append((key, payload, force))

    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", publish)
    return messages


@pytest.fixture
def pictures_on(monkeypatch):
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", True)
    monkeypatch.setattr(runtime.cover_pictures, "state_of", lambda image_id: "ready" if image_id == ONE else "preparing")


def test_scene_content(monkeypatch, pictures_on):
    monkeypatch.setattr(runtime.settings, "bedroom_speakers", "other; quiet room ")
    monkeypatch.setattr(library_payloads, "playlist_uris", ["spotify:playlist:one", PLAYLIST])

    payload = scene.scene_payload(state(), version=4)

    assert payload["track_id"] == "track"
    assert payload["room"] == {"id": "speaker-1", "name": "Quiet Room", "bedroom": True, "display_name": "Quiet Room"}
    assert payload["playlist"] == {"uri": PLAYLIST, "index": 1, "total": 2}
    assert payload["repeat"] == "all"
    assert payload["pictures"] == {
        "current": {"image_id": ONE, "path": f"/v1/knob/pictures/{ONE}.json", "state": "ready"},
        "next": {"image_id": TWO, "path": f"/v1/knob/pictures/{TWO}.json", "state": "preparing"},
        "previous": None,
    }


@pytest.mark.parametrize(("spotify", "knob"), [("off", "off"), ("context", "all"), ("track", "one"), (None, None)])
def test_repeat_names(spotify, knob):
    assert scene.scene_payload(state(repeat_state=spotify), version=1)["repeat"] == knob


def test_scene_without_playback_cover_or_playlist(pictures_on, monkeypatch):
    empty = scene.scene_payload(None, version=1)
    assert (empty["track_id"], empty["room"], empty["playlist"]) == (None, None, None)
    assert empty["pictures"] == {"current": None, "next": None, "previous": None}
    monkeypatch.setattr(library_payloads, "playlist_uris", [])
    assert scene.scene_payload(state(), version=1)["playlist"] == {"uri": PLAYLIST, "index": None, "total": None}
    assert scene.scene_payload(state(raw={}), version=1)["playlist"] is None


def test_bedrooms_by_id_or_name_and_none_by_default(monkeypatch):
    assert not runtime.settings.is_bedroom("speaker-1", "Quiet Room")
    monkeypatch.setattr(runtime.settings, "bedroom_speakers", "speaker-1;;")
    assert runtime.settings.is_bedroom("speaker-1", "Any")
    assert not runtime.settings.is_bedroom("speaker-2", None)
    assert not runtime.settings.is_bedroom("", "")


async def test_scene_is_sent_when_pictures_of_a_shown_song_are_ready(monkeypatch, published):
    monkeypatch.setattr(runtime.broker, "current_state", state())
    await scene.pictures_changed("e" * 40)
    assert published == []
    await scene.pictures_changed(TWO)
    assert [key for key, _, _ in published] == ["scene"]


async def test_full_state_on_request_includes_the_scene(monkeypatch, published):
    monkeypatch.setattr(knob_state.artwork, "schedule_mqtt_art_publish", lambda *_: None)
    monkeypatch.setattr(knob_state, "resolved_context_name", lambda *_, **__: _nothing())
    await knob_state.mqtt_knob_snapshot(1, state(), True)
    assert [(key, force) for key, _, force in published] == [("scene", True), ("control_state", True), ("status", True)]


@pytest.mark.parametrize("broken", ["prepare", "state_of", "scene_payload"])
async def test_a_fault_in_the_new_parts_never_stops_the_state(monkeypatch, broken):
    """Through the real broker: the `state` message has to arrive."""

    def fault(*_args, **_options):
        raise PermissionError("cover-pictures")

    topics = []
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", True)
    monkeypatch.setattr(runtime.cover_pictures, "prepare", lambda _: None)
    monkeypatch.setattr(scene if broken == "scene_payload" else runtime.cover_pictures, broken, fault)
    monkeypatch.setattr(knob_state.artwork, "schedule_mqtt_art_publish", lambda *_: None)
    monkeypatch.setattr(runtime.broker, "_mqtt_snapshot_factory", knob_state.mqtt_knob_snapshot)
    monkeypatch.setattr(runtime.broker, "_mqtt_client", object())
    monkeypatch.setattr(runtime.broker, "_publish_mqtt_json", lambda topic, *_, **__: topics.append(topic))

    await runtime.broker.publish("playback.changed", state())

    assert runtime.broker.mqtt_topic("state") in topics
    assert runtime.broker.mqtt_topic("control_state") in topics


async def _nothing():
    return None


async def test_device_items_name_bedrooms_only_when_there_are_some(monkeypatch):
    monkeypatch.setattr(device_targets, "cached_devices", [{"id": "one", "name": "Quiet Room"}, {"id": "two", "name": "Hall"}])
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: None)

    async def items():
        page = await device_targets.build_devices_page_payload(None, request_id=None, page=3, offset=0, limit=3)
        devices = await device_targets.build_devices_payload(None, request_id=None, offset=0, limit=3)
        return page["items"] + devices["items"]

    before = await items()
    assert not any("bedroom" in item for item in before)
    monkeypatch.setattr(runtime.settings, "bedroom_speakers", "quiet room")
    after = await items()
    assert [item.get("bedroom") for item in after] == [True, None, True, None]
    for old, new in zip(before, after, strict=True):
        # The new field comes last, and the others stay as they were.
        assert json.dumps(new).startswith(json.dumps(old)[:-1])


async def test_the_clock_by_request(monkeypatch):
    monkeypatch.setattr(runtime.settings, "time_zone", "Asia/Tokyo")
    result = await command_flow.handle_mqtt_request({"type": "clock", "request_id": "r"})
    assert (result["utc_offset_s"], result["time_zone"]) == (32400, "Asia/Tokyo")


def test_the_clock_follows_summer_time_and_survives_a_wrong_zone():
    winter, summer = datetime(2030, 1, 1, 12, tzinfo=UTC), datetime(2030, 7, 1, 12, tzinfo=UTC)
    assert clock_payload("Europe/Berlin", winter)["local_time"] == "13:00"
    assert clock_payload("Europe/Berlin", summer)["local_time"] == "14:00"
    assert clock_payload("Europe/Berlin", summer)["epoch_ms"] == int(summer.timestamp() * 1000)
    for name in ("", "No/Where", "../etc/passwd"):
        assert clock_payload(name, summer)["time_zone"] is None


def test_the_config_only_grows_at_the_end_of_its_parts(monkeypatch):
    """Older firmware searches the text for names, so nothing new may come before something old."""
    off = knob_state.mqtt_knob_config()
    monkeypatch.setattr(runtime.settings, "cover_pictures_enabled", True)
    on = knob_state.mqtt_knob_config()

    assert list(on)[-1] == "cover_pictures"
    assert on["protocol"]["features"][-5:] == ["scene", "clock", "recent_playlists", "play_last", COVER_PICTURES_FEATURE]
    assert COVER_PICTURES_FEATURE not in off["protocol"]["features"]
    assert (on["requests"][-1], list(on["topics"])[-1]) == ("clock", "scene")
    assert on["protocol"]["schema_version"] == 2
    assert len(json.dumps(on)) < 16_000  # The knob reads messages up to 32 KB.
    del on["cover_pictures"]
    on["protocol"]["features"].pop()
    assert json.dumps(on) == json.dumps(off)


def test_commands_are_answered_within_four_seconds():
    assert COMMAND_RESULT_DEADLINE_SECONDS < 4
