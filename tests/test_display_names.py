"""Short names for speakers. The real name must stay as it is."""

import json

import pytest

from app import command_flow, device_targets, knob_state, runtime, scene
from app.config import Settings
from app.display_names import display_names, shorten
from app.models import PlaybackSnapshot


@pytest.fixture
def speakers(monkeypatch):
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: None)

    def use(*devices):
        monkeypatch.setattr(device_targets, "cached_devices", [{"id": key, "name": name} for key, name in devices])

    return use


@pytest.mark.parametrize(
    "name, short",
    [
        ("Someone's Kitchen", "Kitchen"),
        ("Someone’s Living Room", "Living Room"),
        ("Someone Else's Speaker", "Speaker"),
        ("James' Speaker", "Speaker"),
        ("Someone's Kid's Room", "Kid's Room"),
        ("iPhone de Alguém", "iPhone"),
        ("S25 de ALGUÉM", "S25"),
        ("Galaxy Tab da Someone da Silva", "Galaxy Tab"),
        ("notebook do Someone", "notebook"),
        ("Someone's Speaker 12345", "Speaker"),
        ("iPhone de Someone 1234567", "iPhone"),
        ("Player (AB12)", "Player"),
        ("Player [AB12]", "Player"),
        ("  Hall  ", "Hall"),
        # Nothing to remove.
        ("Speaker 2", "Speaker 2"),
        ("Speaker 1234", "Speaker 1234"),
        ("Player (big one)", "Player (big one)"),
        ("Sala de Estar", "Sala de Estar"),
        ("Quarto do Bebê", "Quarto do Bebê"),
        ("Caixa de Som", "Caixa de Som"),
        ("Echo de Someone", "Echo de Someone"),
        ("Macaco de Someone", "Macaco de Someone"),
        ("Rock 'n' Roll", "Rock 'n' Roll"),
        # Nothing would be left.
        ("Someone's", "Someone's"),
        ("Someone's 12345", "Someone's"),
        ("12345678", "12345678"),
        ("de Someone", "de Someone"),
        ("(AB12)", "(AB12)"),
        ("", ""),
    ],
)
def test_what_is_removed(name, short):
    assert shorten(name) == short


def names(*devices, chosen=None):
    return display_names([{"id": str(place), "name": name} for place, name in enumerate(devices)], chosen or {})


def test_a_short_name_that_is_not_unique_stays_long():
    assert names("Ana's Echo", "Bob's echo", "Bob's Hall") == ["Ana's Echo", "Bob's echo", "Hall"]
    assert names("Ana's Echo", "Echo") == ["Ana's Echo", "Echo"]
    assert names("Echo 11111", "Echo 22222") == ["Echo 11111", "Echo 22222"]
    assert names(None, "Ana's Echo", "") == [None, "Echo", ""]


def test_a_chosen_name_wins_and_counts_for_the_others():
    chosen = Settings(_env_file=None, SPEAKER_NAMES="ANA'S ECHO = Kitchen ; 1=Desk;broken;=x;y=").speaker_name_map
    assert chosen == {"ana's echo": "Kitchen", "1": "Desk"}
    shown = names("Ana's Echo", "Bob's Echo", "Eve's Echo", "Eve's Desk", chosen=chosen)
    assert shown == ["Kitchen", "Desk", "Echo", "Eve's Desk"]
    assert names("Ana's Echo", "x", chosen={"0": "Same", "x": "Same"}) == ["Same", "Same"]


async def test_devices_keep_the_name_and_are_unique_over_all_pages(speakers):
    speakers(("a", "Ana's Echo"), ("b", "Ana's Hall"), ("c", "Bob's Echo"))
    options = {"request_id": None, "offset": 0, "limit": 2}
    devices = await device_targets.build_devices_payload(None, **options)
    page = await device_targets.build_devices_page_payload(None, page=3, **options)
    assert [item["name"] for item in devices["items"]] == ["Ana's Echo", "Ana's Hall"]
    assert [item["title"] for item in page["items"]] == ["Ana's Echo", "Ana's Hall"]
    for items in (devices["items"], page["items"]):
        assert [item["display_name"] for item in items] == ["Ana's Echo", "Hall"]
    second = await device_targets.build_devices_payload(None, **options | {"offset": 2})
    assert second["items"][0]["display_name"] == "Bob's Echo"


def test_the_room_of_the_scene_has_the_name_of_the_list(speakers, monkeypatch):
    def room(**fields):
        return scene.scene_payload(PlaybackSnapshot(is_playing=True, **fields), version=1)["room"]

    speakers(("a", "Ana's Echo"), ("b", "Ana's Hall"), ("c", "Bob's Echo"))
    assert room(device_id="b", device_name="Ana's Hall")["name"] == "Ana's Hall"
    assert room(device_id="b", device_name="Ana's Hall")["display_name"] == "Hall"
    assert room(device_id="a", device_name="Ana's Echo")["display_name"] == "Ana's Echo"
    assert room(device_id="x", device_name="Eve's Echo")["display_name"] == "Eve's Echo"
    assert room(device_name="Ana's Hall")["display_name"] == "Hall"
    assert room(device_id="b")["display_name"] is None
    monkeypatch.setattr(runtime.settings, "speaker_names", "b=Entrance")
    assert room(device_id="b", device_name="Ana's Hall")["display_name"] == "Entrance"
    monkeypatch.setattr(device_targets, "cached_devices", None)
    assert room(device_id="a", device_name="Ana's Echo")["display_name"] == "Echo"


@pytest.mark.parametrize("way", ["poll", "request"])
async def test_a_new_device_list_also_renews_the_scene(speakers, monkeypatch, way):
    sent = {}

    class Client:
        async def devices(self):
            return {"devices": [{"id": "a", "name": "Ana's Echo"}, {"id": "b", "name": "Bob's Echo"}]}

    async def publish(topic, payload, force=False):
        sent[topic] = json.loads(json.dumps(payload))

    speakers(("a", "Ana's Echo"))
    monkeypatch.setattr(runtime, "spotify", Client())
    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", publish)
    monkeypatch.setattr(
        runtime.broker, "current_state", PlaybackSnapshot(is_playing=True, device_id="a", device_name="Ana's Echo")
    )
    if way == "poll":
        await knob_state.refresh_devices_and_publish(runtime.spotify)
    else:
        await command_flow.handle_mqtt_request({"type": "devices"})
    assert sent["scene"]["room"]["display_name"] == "Ana's Echo"
