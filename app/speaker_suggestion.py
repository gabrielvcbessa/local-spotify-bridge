"""A hint from Home Assistant about the speaker that fits the current room.

The hint only changes the order and the marking of the device list. It never starts, stops or moves
playback.
"""

import json
from typing import Any

from .config import Settings


class SpeakerSuggestion:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._device_id: str | None = None
        self._device_name: str | None = None
        self._room: str | None = None

    def update(self, payload: str) -> bool:
        """Read a topic payload. Plain text is a room or speaker name; an empty payload clears it."""
        before = (self._device_id, self._device_name, self._room)
        text = payload.strip()
        fields: dict[str, Any] = {}
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return False
            fields = parsed if isinstance(parsed, dict) else {}
        elif text:
            fields = {"device_name": text, "room": text}
        self._device_id = _text(fields.get("device_id"))
        self._device_name = _text(fields.get("device_name") or fields.get("speaker"))
        self._room = _text(fields.get("room"))
        return before != (self._device_id, self._device_name, self._room)

    def suggested_device_id(self, devices: list[dict[str, Any]]) -> str | None:
        usable = [device for device in devices if device.get("id") and not device.get("is_restricted")]
        if self._device_id:
            for device in usable:
                if device["id"] == self._device_id:
                    return self._device_id
        for name in (self._device_name, self._settings.room_speaker_map.get((self._room or "").casefold())):
            match = _by_name(usable, name)
            if match is not None:
                return match
        return self._by_room(usable)

    def _by_room(self, devices: list[dict[str, Any]]) -> str | None:
        if not self._room:
            return None
        room = self._room.casefold()
        matches = [device["id"] for device in devices if room in str(device.get("name") or "").casefold()]
        # Two speakers in one room: a guess would be wrong half of the time.
        return matches[0] if len(matches) == 1 else None

    def ordered(self, devices: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
        suggested = self.suggested_device_id(devices)
        if suggested is None:
            return devices, None
        first = [device for device in devices if device.get("id") == suggested]
        return first + [device for device in devices if device.get("id") != suggested], suggested


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return None if value.casefold() in {"", "unknown", "unavailable", "none", "not_home"} else value


def _by_name(devices: list[dict[str, Any]], name: str | None) -> str | None:
    if not name:
        return None
    wanted = name.casefold()
    for device in devices:
        if str(device.get("name") or "").casefold() == wanted:
            return device["id"]
    return None
