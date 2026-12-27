"""The retained `scene` message: what the light design of the knob needs beside the older topics.

It is a topic of its own, so firmware that does not know it never receives it.
"""

import logging
from typing import Any

from . import device_targets, library_payloads, runtime
from .cover_pictures import description_path, state_covers, upcoming_covers
from .display_names import display_names
from .knob_mqtt import envelope
from .models import PlaybackSnapshot
from .mqtt_contract import MQTT_KNOB_SCHEMA_VERSION
from .tidy_names import shown_names


logger = logging.getLogger(__name__)

REPEAT_MODES = {"off": "off", "context": "all", "track": "one"}


def scene_payload(state: PlaybackSnapshot | None, *, version: int) -> dict[str, Any]:
    payload = {
        "schema_version": MQTT_KNOB_SCHEMA_VERSION,
        "track_id": state.item_id if state else None,
        "room": _room(state),
        "playlist": _playlist(state),
        "repeat": REPEAT_MODES.get(state.repeat_state or "") if state else None,
        "pictures": _pictures(state),
        "last": None if state is not None and state.is_playing else last_played(),
        "upcoming": _upcoming_pictures(state),
    }
    return envelope(version=version, payload=payload)


def _room(state: PlaybackSnapshot | None) -> dict[str, Any] | None:
    if state is None or not (state.device_id or state.device_name):
        return None
    return _speaker(state.device_id, state.device_name)


def _speaker(device_id: str | None, name: str | None) -> dict[str, Any]:
    return {
        "id": device_id,
        "name": name,
        "bedroom": runtime.settings.is_bedroom(device_id, name),
        "display_name": _display_name(device_id, name),
    }


def last_played() -> dict[str, Any] | None:
    """The last playlist and its room, as long as both are still there."""
    playlist = library_payloads.last_playlist()
    speaker = device_targets.last_room()
    if playlist is None or speaker is None or speaker.get("is_restricted"):
        return None
    name = playlist.get("name")
    uri = playlist["uri"]
    known = library_payloads.playlist_uris
    return {
        "playlist": {"uri": uri, "name": name, "index": known.index(uri) if uri in known else None}
        | shown_names(name, key="display_name", playlist=True),
        "room": _speaker(speaker["id"], speaker.get("name")),
    }


def _display_name(device_id: str | None, name: str | None) -> str | None:
    """The same name as in the `devices` message, also for a speaker that is not in the list."""
    room = {"id": device_id, "name": name}
    others = [
        device
        for device in device_targets.cached_devices or []
        if (device.get("id") != device_id if device_id else device.get("name") != name)
    ]
    return display_names([room, *others], runtime.settings.speaker_name_map)[0]


def _playlist(state: PlaybackSnapshot | None) -> dict[str, Any] | None:
    """The place of the playing playlist in the list that `library_playlists` returns."""
    context = state.raw.get("context") if state is not None and isinstance(state.raw, dict) else None
    uri = context.get("uri") if isinstance(context, dict) and context.get("type") == "playlist" else None
    if not uri:
        return None
    known = library_payloads.playlist_uris
    return {"uri": uri, "index": known.index(uri) if uri in known else None, "total": len(known) or None}


def _pictures(state: PlaybackSnapshot | None) -> dict[str, Any] | None:
    """For each song null without a cover: the knob has a light of its own for that."""
    if not runtime.cover_pictures.enabled:
        return None
    return {place: _picture(cover) for place, cover in state_covers(state).items()}


def _upcoming_pictures(state: PlaybackSnapshot | None) -> list[dict[str, Any] | None]:
    """As many entries as `upcoming` in the `state` message, unless there are no pictures at all."""
    if not runtime.cover_pictures.enabled:
        return []
    return [_picture(cover) for cover in upcoming_covers(state)]


def _picture(cover: tuple[str, str] | None) -> dict[str, Any] | None:
    if cover is None:
        return None
    return {
        "image_id": cover[0],
        "path": description_path(cover[0]),
        "state": runtime.cover_pictures.state_of(cover[0]),
    }


async def publish_scene(state: PlaybackSnapshot | None, *, force: bool = False) -> None:
    """Never raises: the older messages of the knob must go out whatever happens here."""
    try:
        await runtime.broker.publish_mqtt_retained(
            "scene", scene_payload(state, version=runtime.broker.version), force=force
        )
    except Exception:
        logger.exception("Could not publish the scene")


async def update_scene(state: PlaybackSnapshot | None, *, force: bool = False) -> None:
    """Prepare the pictures and announce them. Never raises."""
    try:
        runtime.cover_pictures.prepare(state)
    except Exception:
        logger.exception("Could not prepare the song pictures")
    await publish_scene(state, force=force)


async def pictures_changed(image_id: str) -> None:
    state = runtime.broker.current_state
    if any(cover and cover[0] == image_id for cover in (*state_covers(state).values(), *upcoming_covers(state))):
        await publish_scene(state)
