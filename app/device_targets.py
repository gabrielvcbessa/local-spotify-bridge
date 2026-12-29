"""Device list, target speaker and the readiness checks before a live command."""

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import HTTPException

from . import knob_state, runtime
from .errors import DeviceNotSafeForControl
from .journal import journal
from .knob_mqtt import devices_payload, envelope
from .spotify import SpotifyClient
from .store import TargetDevice


cached_devices: list[dict[str, Any]] | None = None
# On the monotonic clock.
cached_devices_at: float | None = None
# A list this young is good enough to try a move. Spotify says when it is wrong.
DEVICES_RECENT_SECONDS = 60.0


class TargetNotReadyForLiveControl(ValueError):
    def __init__(self, command_type: str, readiness: dict[str, Any]) -> None:
        risks = readiness.get("risks", [])
        risk_text = ",".join(str(risk) for risk in risks) if isinstance(risks, list) and risks else "unknown"
        super().__init__(f"{command_type} target is not ready for live control: {risk_text}")
        self.command_type = command_type
        self.readiness = readiness


async def send_to_player(
    client: SpotifyClient, command_type: str, explicit: Any, send: Callable[[str | None], Awaitable[None]]
) -> str | None:
    """Send a command to a named speaker, or else to the one that plays. Returns the speaker that had to be named.

    Spotify decides whether there is a player. No stored speaker, device list or earlier look refuses before that:
    they can all be older than the music. Only after a 404, when nothing happened, the speaker is looked for.
    """
    device_id = explicit_device_id(explicit)
    if device_id is None:
        try:
            await send(None)
            return None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            device_id = await device_without_player(client, command_type)
            journal.record("no_player", command=command_type, tries_speaker=device_id or "none")
            if device_id is None:
                raise
    await send(device_id)
    return device_id


async def rest_send_to_player(
    client: SpotifyClient, command_type: str, explicit: Any, send: Callable[[str | None], Awaitable[None]]
) -> None:
    try:
        await send_to_player(client, command_type, explicit, send)
    except TargetNotReadyForLiveControl as exc:
        await knob_state.publish_mqtt_status(command_type=command_type, command_ok=False, command_error=str(exc), force_publish=True)
        raise HTTPException(status_code=409, detail={"message": str(exc), "readiness": exc.readiness}) from exc


def explicit_device_id(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


async def current_devices(client: SpotifyClient, *, refresh: bool = False) -> list[dict[str, Any]]:
    global cached_devices, cached_devices_at
    if cached_devices is not None and not refresh:
        return cached_devices

    payload = await client.devices()
    devices = payload.get("devices", []) if isinstance(payload, dict) else []
    cached_devices, cached_devices_at = devices, time.monotonic()
    journal.changed("speakers", [
        {key: device.get(key) for key in ("name", "id", "type", "is_active", "is_restricted", "supports_volume", "volume_percent")}
        for device in devices
    ])
    return devices


async def move_to_device(client: SpotifyClient, device_id: str, *, play: bool) -> None:
    """Move the music at once when a recent list has this speaker, and ask for the list again only when Spotify refuses."""

    async def is_safe(*, refresh: bool) -> dict[str, Any]:
        return await target_device_readiness(client, TargetDevice(device_id=device_id), refresh=refresh)

    if cached_devices_at is not None and time.monotonic() - cached_devices_at < DEVICES_RECENT_SECONDS:
        if (await is_safe(refresh=False)).get("safe_for_live_control", False):
            try:
                await client.transfer_playback(device_id, play)
                return
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                # No such speaker, so nothing moved. A new list says why, or that it is back.
    readiness = await is_safe(refresh=True)
    if not readiness.get("safe_for_live_control", False):
        raise DeviceNotSafeForControl("transfer", readiness.get("risks", []))
    await client.transfer_playback(device_id, play)


def active_device_id(devices: list[dict[str, Any]]) -> str | None:
    for device in devices:
        if device.get("is_active"):
            device_id = device.get("id")
            return device_id if isinstance(device_id, str) else None
    return None


def active_device_from_list(devices: list[dict[str, Any]]) -> dict[str, Any] | None:
    for device in devices:
        if device.get("is_active"):
            return device
    return None


def target_device_from_list(devices: list[dict[str, Any]], target: TargetDevice) -> dict[str, Any] | None:
    if target.device_id:
        for device in devices:
            if device.get("id") == target.device_id:
                return device
    if target.device_name:
        target_name = target.device_name.casefold()
        for device in devices:
            if str(device.get("name", "")).casefold() == target_name:
                return device
    return None


def last_room() -> dict[str, Any] | None:
    """The speaker that played last, if Spotify still lists it."""
    room = runtime.recent_playlists.room
    if room is None or cached_devices is None:
        return None
    device = target_device_from_list(cached_devices, TargetDevice(device_id=room["id"], device_name=room["name"]))
    return device if device is not None and device.get("id") else None


def target_device_readiness_from_devices(
    target: TargetDevice | None,
    devices: list[dict[str, Any]] | None,
    *,
    checked_at: str,
) -> dict[str, Any]:
    if target is None:
        return {
            "checked_at": checked_at,
            "last_update_at": checked_at,
            "source": "cached_devices" if devices is not None else "unavailable",
            "target": None,
            "resolved_device_id": None,
            "safe_for_live_control": False,
            "ready_for_live_control": False,
            "playback_ready_for_live_control": False,
            "active": False,
            "restricted": False,
            "volume_control_supported": False,
            "muted_or_zero_volume": False,
            "risks": ["target_not_configured"],
        }
    if devices is None:
        return {
            "checked_at": checked_at,
            "last_update_at": checked_at,
            "source": "unavailable",
            "target": target.model_dump(mode="json"),
            "resolved_device_id": None,
            "safe_for_live_control": False,
            "ready_for_live_control": False,
            "playback_ready_for_live_control": False,
            "active": False,
            "restricted": False,
            "volume_control_supported": False,
            "muted_or_zero_volume": False,
            "risks": ["devices_not_cached"],
            "device": None,
        }

    device = target_device_from_list(devices, target)
    risks: list[str] = []
    if device is None:
        risks.append("target_not_found")
    device_id = device.get("id") if isinstance(device, dict) else None
    if not device_id:
        risks.append("missing_device_id")
    if isinstance(device, dict) and device.get("is_restricted"):
        risks.append("restricted_device")
    if isinstance(device, dict) and not device.get("is_active"):
        risks.append("inactive_device")
    if isinstance(device, dict) and not device.get("supports_volume"):
        risks.append("volume_unavailable")
    muted_or_zero_volume = isinstance(device, dict) and device.get("supports_volume") and device.get("volume_percent") == 0
    if muted_or_zero_volume:
        risks.append("zero_volume")

    safe_for_live_control = bool(device_id) and "restricted_device" not in risks
    playback_ready_for_live_control = safe_for_live_control and "inactive_device" not in risks
    ready_for_live_control = safe_for_live_control and not any(
        risk in risks for risk in ("inactive_device", "volume_unavailable", "zero_volume")
    )
    return {
        "checked_at": checked_at,
        "last_update_at": checked_at,
        "source": "cached_devices",
        "target": target.model_dump(mode="json"),
        "resolved_device_id": device_id if isinstance(device_id, str) else None,
        "safe_for_live_control": safe_for_live_control,
        "ready_for_live_control": ready_for_live_control,
        "playback_ready_for_live_control": playback_ready_for_live_control,
        "active": bool(device.get("is_active")) if isinstance(device, dict) else False,
        "restricted": bool(device.get("is_restricted")) if isinstance(device, dict) else False,
        "volume_control_supported": bool(device.get("supports_volume")) if isinstance(device, dict) else False,
        "muted_or_zero_volume": bool(muted_or_zero_volume),
        "risks": risks,
        "device": {
            "id": device.get("id"),
            "name": device.get("name"),
            "type": device.get("type"),
            "is_active": bool(device.get("is_active")),
            "is_restricted": bool(device.get("is_restricted")),
            "volume_control_supported": bool(device.get("supports_volume")),
            "volume_percent": device.get("volume_percent"),
        }
        if isinstance(device, dict)
        else None,
    }


def cached_target_readiness(target: TargetDevice | None) -> dict[str, Any]:
    return target_device_readiness_from_devices(
        target,
        cached_devices,
        checked_at=datetime.now(UTC).isoformat(),
    )


def active_playback_fallback_readiness(
    target: TargetDevice | None,
    devices: list[dict[str, Any]] | None,
    *,
    checked_at: str,
) -> dict[str, Any] | None:
    """The speaker that plays, when it is not the stored one. Why the stored one does not play makes no difference."""
    if target is None or devices is None:
        return None
    target_readiness = target_device_readiness_from_devices(target, devices, checked_at=checked_at)
    if target_readiness["active"]:
        return None
    active_device = active_device_from_list(devices)
    active_id = active_device.get("id") if isinstance(active_device, dict) else None
    if not isinstance(active_id, str) or not active_id:
        return None
    if active_device.get("is_restricted"):
        return None
    fallback_target = TargetDevice(device_id=active_id, device_name=active_device.get("name") if isinstance(active_device.get("name"), str) else None)
    readiness = target_device_readiness_from_devices(fallback_target, devices, checked_at=checked_at)
    readiness["source"] = "active_playback_fallback"
    readiness["configured_target"] = target.model_dump(mode="json")
    readiness["fallback_reason"] = "configured_target_inactive"
    return readiness


def effective_cached_target_readiness(target: TargetDevice | None) -> dict[str, Any]:
    checked_at = datetime.now(UTC).isoformat()
    fallback = active_playback_fallback_readiness(target, cached_devices, checked_at=checked_at)
    if fallback is not None:
        return fallback
    return target_device_readiness_from_devices(target, cached_devices, checked_at=checked_at)


async def target_device_readiness(
    client: SpotifyClient,
    target: TargetDevice | None,
    *,
    refresh: bool,
) -> dict[str, Any]:
    checked_at = datetime.now(UTC).isoformat()
    devices = await current_devices(client, refresh=refresh)
    return target_device_readiness_from_devices(target, devices, checked_at=checked_at)


async def device_without_player(client: SpotifyClient, command_type: str) -> str | None:
    """Spotify said that nothing plays. A new list may show a speaker that plays after all; None is no idea at all."""
    target = runtime.store.get_target_device()
    devices = await current_devices(client, refresh=True)
    active = active_device_from_list(devices)
    active_id = explicit_device_id(active.get("id")) if active is not None else None
    if active is not None and active_id and not active.get("is_restricted"):
        if target is not None and target.device_id != active_id:
            name = active.get("name")
            runtime.store.set_target_device(TargetDevice(device_id=active_id, device_name=name if isinstance(name, str) else None))
        return active_id
    if target is None:
        return None
    readiness = target_device_readiness_from_devices(target, devices, checked_at=datetime.now(UTC).isoformat())
    if command_type == "volume_set":
        return explicit_device_id(readiness["resolved_device_id"])  # A volume makes no sound, so a silent speaker takes it.
    raise TargetNotReadyForLiveControl(command_type, readiness)


async def build_devices_payload(
    client: SpotifyClient,
    *,
    request_id: str | None,
    offset: int,
    limit: int,
    refresh: bool = False,
) -> dict[str, Any]:
    devices, suggested_device_id = runtime.speaker_suggestion.ordered(await current_devices(client, refresh=refresh))
    return devices_payload(
        version=runtime.broker.version,
        request_id=request_id,
        devices=devices,
        active_device_id=active_device_id(devices),
        target=runtime.store.get_target_device(),
        offset=offset,
        limit=limit,
        suggested_device_id=suggested_device_id,
        is_bedroom=runtime.settings.is_bedroom,
        speaker_names=runtime.settings.speaker_name_map,
    )


async def build_devices_page_payload(
    client: SpotifyClient,
    *,
    request_id: str | None,
    page: int,
    offset: int,
    limit: int,
    refresh: bool = False,
) -> dict[str, Any]:
    devices = await build_devices_payload(client, request_id=request_id, offset=offset, limit=limit, refresh=refresh)
    items = [
        {
            "slot": item["slot"],
            "id": item["id"],
            "uri": f"spotify:device:{item['id']}" if item.get("id") else None,
            "title": item.get("name") or "Spotify device",
            "subtitle": item.get("type"),
            "image_url": None,
            "duration_ms": None,
            "track_count": None,
            "playable": True,
            "expandable": False,
            "item_kind": "device",
            "suggested": item["suggested"],
            "display_name": item["display_name"],
        }
        | ({"bedroom": True} if item.get("bedroom") else {})
        for item in devices["items"]
    ]
    payload = {
        "request_id": request_id,
        "page": page,
        "kind": "devices",
        "parent": None,
        "title": "Devices",
        "offset": devices["offset"],
        "limit": devices["limit"],
        "total": devices["total"],
        "items": items,
    }
    return envelope(version=runtime.broker.version, payload=payload, hash_payload={k: v for k, v in payload.items() if k != "request_id"})
