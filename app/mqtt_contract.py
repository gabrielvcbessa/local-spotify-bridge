from typing import Any

from .art import ArtOptions
from .context_cache import playback_context_parts
from .knob_mqtt import envelope
from .mqtt_commands import MQTT_READY_TARGET_GUARDED_COMMANDS
from .models import PlaybackSnapshot
from .tidy_names import shown_names


MQTT_KNOB_PROTOCOL_NAME = "rotary-mqtt-knob"
MQTT_KNOB_SCHEMA_VERSION = 2
MQTT_KNOB_MIN_CLIENT_SCHEMA_VERSION = 2
MQTT_KNOB_MAX_CLIENT_SCHEMA_VERSION = 2

MQTT_KNOB_FEATURES = [
    "control_state",
    "library_browse",
    "devices",
    "command_request_id",
    "idempotent_command_result",
    "command_latency",
    "command_state_refresh_result",
    "command_device_refresh_result",
    "command_result_metadata",
    "command_playback_expectation",
    "command_phase",
    "command_state_convergence",
    "queue_status_metadata",
    "status_command_metadata",
    "status_command_ok",
    "status_command_error",
    # Firmware in the field refuses a bridge without this name, although it loads covers over HTTP.
    # Whether covers are really published is told by art.topics and MQTT_ART_ENABLED.
    "retained_rgb565_art",
    "freshness",
    "play_on_device",
    "error_codes",
    "signed_ota",
    "scene",
    "clock",
    "recent_playlists",
    "play_last",
]
# Only listed while COVER_PICTURES_ENABLED is on.
COVER_PICTURES_FEATURE = "cover_pictures"

MQTT_KNOB_COMMANDS = [
    "play_pause",
    "play",
    "pause",
    "next",
    "previous",
    "volume_set",
    "seek",
    "select_source",
    "transfer",
    "shuffle_set",
    "repeat_set",
    "save_current_track",
    "unsave_current_track",
    "play_library_item",
    "play_last",
]

MQTT_KNOB_REQUESTS = ["library_root", "library_page", "library_playlists", "devices", "refresh", "clock"]

MQTT_KNOB_BACKEND_CAPABILITIES: dict[str, Any] = {
    "backend": "local_spotify_bridge",
    "transport": "spotify_web_api",
    "architecture": {
        "role": "lan_spotify_web_api_proxy",
        "control_plane": "bridge",
        "client_contract": "mqtt_retained_state_and_rpc",
        "recommended_client_transport": "mqtt",
        "on_device_direct_transport": "not_available",
        "direct_spotify_on_device": False,
        "direct_spotify_bridge_proxy": True,
        "direct_spotify_on_device_blocker": "requires_browser_pairing_and_token_storage_hardening",
        "direct_spotify_migration_next": "firmware_token_refresh_and_playback_commands",
        "oauth_owner": "local_bridge",
        "token_storage": "bridge_runtime_or_environment",
        "profile_model": "profile_registry",
        "multi_profile_selection": True,
        "multi_profile_selection_blocker": "",
    },
    "runtime_states": [
        "configured",
        "connecting",
        "authenticated",
        "target_ready",
        "command_pending",
        "degraded",
    ],
    "playback": {
        "read_state": True,
        "play_pause": True,
        "next_previous": True,
        "seek": True,
        "shuffle_repeat": True,
        "volume": True,
    },
    "library": {
        "playlists": True,
        "playlist_tracks": True,
        "saved_tracks": True,
        "recent_tracks": True,
    },
    "devices": {
        "list": True,
        "transfer": True,
        "readiness": True,
        "readiness_contract": {
            "safe_for_live_control": "resolved_unrestricted_target",
            "ready_for_live_control": "resolved_unrestricted_active_volume_controllable_nonzero_target",
            "playback_ready_for_live_control": "resolved_unrestricted_active_target",
            "risk_taxonomy": [
                "target_not_configured",
                "devices_not_cached",
                "target_not_found",
                "missing_device_id",
                "restricted_device",
                "inactive_device",
                "volume_unavailable",
                "zero_volume",
            ],
            "muted_or_zero_volume_field": True,
            "last_update_at_field": True,
            "guarded_commands": list(MQTT_READY_TARGET_GUARDED_COMMANDS),
            "explicit_device_id_bypasses_target_gate": True,
            "volume_set_guard": "allowed_to_fix_zero_volume_target",
        },
        "volume_control": True,
    },
    "art": {
        "current": True,
        "adjacent": True,
        "rgb565": True,
    },
}


def mqtt_backend_capabilities(profile_registry: dict[str, Any] | None = None) -> dict[str, Any]:
    capabilities = dict(MQTT_KNOB_BACKEND_CAPABILITIES)
    architecture = dict(capabilities["architecture"])
    registry = profile_registry or {
        "schema_version": 1,
        "active_profile_id": "default",
        "profiles": [
            {
                "id": "default",
                "name": "Local bridge",
                "credential_owner": "local_bridge",
                "token_storage": "bridge_runtime_or_environment",
                "active": True,
            }
        ],
        "selection_supported": True,
        "selection_transport": "bridge_profile_registry",
    }
    architecture["profile_registry"] = registry
    architecture["active_profile_id"] = registry.get("active_profile_id", "")
    architecture["profile_count"] = len(registry.get("profiles") or [])
    architecture["multi_profile_selection"] = bool(registry.get("selection_supported", True))
    architecture["multi_profile_selection_blocker"] = ""
    capabilities["architecture"] = architecture
    return capabilities


def mqtt_protocol_payload(*, cover_pictures: bool = False) -> dict[str, Any]:
    return {
        "name": MQTT_KNOB_PROTOCOL_NAME,
        "schema_version": MQTT_KNOB_SCHEMA_VERSION,
        "min_client_schema_version": MQTT_KNOB_MIN_CLIENT_SCHEMA_VERSION,
        "max_client_schema_version": MQTT_KNOB_MAX_CLIENT_SCHEMA_VERSION,
        "features": MQTT_KNOB_FEATURES + ([COVER_PICTURES_FEATURE] if cover_pictures else []),
    }


def mqtt_knob_config_payload(
    *,
    device_id: str,
    qos: int,
    topics: dict[str, str],
    base_url: str,
    art_options: ArtOptions,
    build: dict[str, Any] | None = None,
    profile_registry: dict[str, Any] | None = None,
    cover_pictures: bool = False,
) -> dict[str, Any]:
    payload = {
        "schema_version": MQTT_KNOB_SCHEMA_VERSION,
        "protocol": mqtt_protocol_payload(cover_pictures=cover_pictures),
        "device_id": device_id,
        "qos": qos,
        "retain": {
            "state": True,
            "control_state": True,
            "config": True,
            "library_root": True,
            "library_page": True,
            "library_playlists": True,
            "devices": True,
            "status": True,
            "command_result": False,
            "freshness": False,
            "request_result": False,
        },
        "topics": topics,
        "http": {
            "base_url": base_url,
            "snapshot_url": f"{base_url}/v1/knob/snapshot",
            "art_url": (
                f"{base_url}/v1/knob/art/current.rgb565"
                f"?size={art_options.size}&format=rotary-lvgl&variant={art_options.variant}"
            ),
        },
        "art": {
            "size": art_options.size,
            "format": "rgb565",
            "swap": art_options.swap,
            "variant": art_options.variant,
            "byte_order": art_options.byte_order,
            "topics": {
                name: topics[f"art_{name}"] for name in ("current", "next", "previous") if f"art_{name}" in topics
            },
        },
        "commands": MQTT_KNOB_COMMANDS,
        "requests": MQTT_KNOB_REQUESTS,
        "capabilities": mqtt_backend_capabilities(profile_registry),
        "limits": {
            "knob_visible_rows": 3,
            "library_page_limit": 3,
            "library_playlists_window_limit": 10,
            "max_title_chars": 64,
            "max_subtitle_chars": 64,
        },
    }
    if build is not None:
        payload["build"] = build
    # New blocks go to the end: older firmware takes the first place where it finds a name.
    if cover_pictures:
        payload["cover_pictures"] = {
            "description": "/v1/knob/pictures/{image_id}.json",
            "names": ["cover", "held", "light", "glow", "tile", "full"],
            "format": "jpeg",
        }
    return payload


def mqtt_control_state_payload(
    version: int,
    state: PlaybackSnapshot | None,
    *,
    context_name: str | None = None,
) -> dict[str, Any]:
    context: dict[str, str | None] | None = None
    if state is not None:
        context_parts = playback_context_parts(state)
        display_name = context_name or context_parts["name"]
        if context_parts["type"] != "playlist":
            display_name = context_parts["name"] or state.album
        display_name = display_name or state.album
        context = {
            "type": context_parts["type"],
            "uri": context_parts["uri"],
            "id": context_parts["id"],
            "display_name": display_name,
            "fallback_name": state.album,
        } | shown_names(display_name, playlist=context_parts["type"] == "playlist")
    payload: dict[str, Any] = {
        "playing": bool(state.is_playing) if state else False,
        "track_id": state.item_id if state else None,
        "track_uri": state.item_uri if state else None,
        "track_saved": state.item_saved if state else None,
        "title": state.title if state else None,
        "artist_text": ", ".join(state.artists) if state and state.artists else None,
        "progress_ms": state.progress_ms if state else None,
        "duration_ms": state.duration_ms if state else None,
        "device": {
            "id": state.device_id if state else None,
            "name": state.device_name if state else None,
            "type": state.device_type if state else None,
            "is_active": state.device_is_active if state else None,
            "volume_percent": state.device_volume_percent if state else None,
            "volume_control_supported": state.volume_control_supported if state else False,
        },
        "context": context,
        "shuffle": state.shuffle_state if state else None,
        "repeat": state.repeat_state if state else None,
    } | (shown_names(state.title, state.artists) if state else {})
    for name in ("smart_shuffle", "shuffle_locked", "repeat_locked"):
        if state and getattr(state, name) is not None:
            payload[name] = getattr(state, name)
    return envelope(version=version, payload=payload)
