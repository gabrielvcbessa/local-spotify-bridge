import json

import pytest

from app import background, device_targets, runtime
from app.config import Settings
from app.speaker_suggestion import SpeakerSuggestion


DEVICES = [
    {"id": "phone", "name": "Phone", "type": "Smartphone", "is_active": True},
    {"id": "kitchen", "name": "Kitchen speaker", "type": "Speaker", "is_active": False},
    {"id": "office", "name": "Desk", "type": "Speaker", "is_active": False},
    {"id": "tv", "name": "Bedroom TV", "type": "TV", "is_active": False},
    {"id": "lamp", "name": "Bedroom lamp", "type": "Speaker", "is_active": False},
    {"id": "locked", "name": "Hall", "type": "Speaker", "is_restricted": True},
]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("Kitchen speaker", "kitchen"),
        ("kitchen", "kitchen"),
        ("Office", "office"),
        ('{"device_id":"tv"}', "tv"),
        ('{"device_name":"desk"}', "office"),
        ('{"room":"kitchen"}', "kitchen"),
        ('{"device_id":"gone","room":"kitchen"}', "kitchen"),
        ("bedroom", None),
        ("hall", None),
        ("garden", None),
        ("unknown", None),
        ("", None),
        ("{broken", None),
        ("[1]", None),
    ],
)
def test_payloads_resolve_to_at_most_one_speaker(payload, expected):
    suggestion = SpeakerSuggestion(Settings(ROOM_SPEAKERS="office=Desk; attic = ;", _env_file=None))
    suggestion.update(payload)

    ordered, suggested = suggestion.ordered(DEVICES)

    assert suggested == expected
    assert sorted(device["id"] for device in ordered) == sorted(device["id"] for device in DEVICES)
    if expected:
        assert ordered[0]["id"] == expected
        assert [d for d in ordered if d["id"] != expected] == [d for d in DEVICES if d["id"] != expected]
    else:
        assert ordered == DEVICES


def test_a_broken_payload_keeps_the_last_hint():
    suggestion = SpeakerSuggestion(Settings(_env_file=None))
    assert suggestion.update("kitchen") is True
    assert suggestion.update("kitchen") is False
    assert suggestion.update("{broken") is False
    assert suggestion.suggested_device_id(DEVICES) == "kitchen"


class NoSpotify:
    spotify_configured = True

    def __getattr__(self, name):
        raise AssertionError(f"a suggestion must not call Spotify ({name})")


@pytest.mark.asyncio
async def test_hint_republishes_the_list_and_never_touches_playback(monkeypatch):
    published = []

    async def publish(topic, payload, *, force=False):
        published.append((topic, payload))

    monkeypatch.setattr(runtime, "spotify", NoSpotify())
    monkeypatch.setattr(device_targets, "cached_devices", list(DEVICES))
    monkeypatch.setattr(runtime, "speaker_suggestion", SpeakerSuggestion(runtime.settings))
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: None)
    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", publish)

    await background.handle_speaker_suggestion("kitchen", True)
    await background.handle_speaker_suggestion("kitchen", True)

    [(topic, payload)] = published
    assert topic == "devices"
    assert [item["id"] for item in payload["items"]][:2] == ["kitchen", "phone"]
    assert [item["suggested"] for item in payload["items"]] == [True] + [False] * 5
    assert payload["active_device_id"] == "phone"

    page = await device_targets.build_devices_page_payload(NoSpotify(), request_id=None, page=3, offset=0, limit=3)
    assert page["items"][0]["suggested"] is True
    json.dumps(page)


def test_topic_setting():
    assert Settings(_env_file=None).effective_speaker_suggestion_topic == "local-spotify-bridge/suggested_speaker"
    assert Settings(SPEAKER_SUGGESTION_TOPIC="home/room", _env_file=None).effective_speaker_suggestion_topic == "home/room"
