import pytest

from app import artwork, knob_state, runtime
from app.art import ArtOptions
from app.models import PlaybackSnapshot


STATE = PlaybackSnapshot(
    is_playing=True,
    album_art_id="cover",
    album_art_url="https://i.scdn.co/image/cover",
    next_track={"album_art_id": "next", "album_art_url": "https://i.scdn.co/image/next"},
)


@pytest.fixture
def mqtt(monkeypatch):
    published = []

    class Client:
        def publish(self, topic, payload, qos=0, retain=False):
            published.append((topic, payload, retain))

    monkeypatch.setattr(runtime.broker, "_mqtt_client", Client())
    monkeypatch.setattr(runtime.broker, "_mqtt_payload_fingerprints", {})
    monkeypatch.setattr(artwork, "mqtt_art_cleared", False)
    return published


@pytest.fixture
def prepared(monkeypatch):
    images = []

    async def cached(_client, image_id, _url, _options):
        images.append(image_id)
        return b"pixels"

    monkeypatch.setattr(artwork, "cached_rgb565_art", cached)
    return images


@pytest.mark.asyncio
async def test_covers_are_prepared_for_http_but_not_published_by_default(mqtt, prepared):
    await artwork.publish_mqtt_art_payloads(None, STATE, ArtOptions(size=360))

    assert prepared == ["cover", "next"]
    assert mqtt == []


@pytest.mark.asyncio
async def test_covers_are_published_when_enabled(mqtt, prepared, monkeypatch):
    monkeypatch.setattr(runtime.settings, "mqtt_art_enabled", True)

    await artwork.publish_mqtt_art_payloads(None, STATE, ArtOptions(size=360))
    await artwork.clear_unused_mqtt_art()

    assert mqtt == [
        ("rotary/knob/art/current/rgb565", b"pixels", True),
        ("rotary/knob/art/next/rgb565", b"pixels", True),
    ]


@pytest.mark.asyncio
async def test_old_retained_covers_are_cleared_once(mqtt):
    await artwork.clear_unused_mqtt_art()
    await artwork.clear_unused_mqtt_art()

    assert mqtt == [(f"rotary/knob/art/{name}/rgb565", "", True) for name in ("current", "next", "previous")]


def test_topics_are_advertised_only_when_enabled(monkeypatch):
    config = knob_state.mqtt_knob_config()
    assert not [name for name in config["topics"] if name.startswith("art_")]
    assert config["art"]["topics"] == {}
    # The firmware in the field calls the bridge outdated when this name is missing.
    assert "retained_rgb565_art" in config["protocol"]["features"]

    monkeypatch.setattr(runtime.settings, "mqtt_art_enabled", True)
    config = knob_state.mqtt_knob_config()
    assert config["topics"]["art_current"] == config["art"]["topics"]["current"] == "rotary/knob/art/current/rgb565"
