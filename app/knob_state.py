"""State, status and config payloads for the knob, and the refreshes that publish them."""

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from . import artwork, background, device_targets, runtime, scene
from .config import REQUIRED_SPOTIFY_FEATURE_SCOPES
from .context_cache import playback_context_parts, schedule_playlist_resolve
from .knob import knob_snapshot
from .knob_mqtt import stable_hash, status_payload
from .models import PlaybackSnapshot
from .mqtt_commands import mqtt_command_policy
from .mqtt_contract import mqtt_control_state_payload, mqtt_knob_config_payload
from .spotify import SpotifyClient
from .store import TargetDevice


LIBRARY_WRITE_COMMANDS = {"save_current_track", "unsave_current_track"}


def spotify_library_write_scope_issue(command_result: dict[str, Any] | None) -> dict[str, str] | None:
    if not isinstance(command_result, dict) or command_result.get("ok") is not False:
        return None
    if command_result.get("command") not in LIBRARY_WRITE_COMMANDS:
        return None
    error = str(command_result.get("error") or "")
    envelope = command_result.get("error_envelope") if isinstance(command_result.get("error_envelope"), dict) else {}
    message = str(envelope.get("message") or error)
    combined = f"{error}\n{message}"
    if "403" not in combined and "Forbidden" not in combined:
        return None
    if "/v1/me/tracks" not in combined:
        return None
    return {
        "code": "spotify_library_write_forbidden",
        "title": "Spotify library access denied",
        "detail": "Spotify rejected the Like/Unlike library-write request.",
        "recovery_action": "Open /v1/auth/login and grant library access again.",
    }


def direct_spotify_status(client: SpotifyClient | None = None) -> dict[str, Any]:
    client = client or runtime.spotify
    token_source = getattr(client, "refresh_token_source", "none")
    requested_scopes = runtime.settings.spotify_scope_list
    required_feature_scopes = list(REQUIRED_SPOTIFY_FEATURE_SCOPES)
    missing_required_scopes = [
        scope for scope in required_feature_scopes if scope not in requested_scopes
    ]
    scope_issue = spotify_library_write_scope_issue(runtime.broker.last_mqtt_command_result)
    if scope_issue is not None and "user-library-modify" not in missing_required_scopes:
        missing_required_scopes.append("user-library-modify")
    return {
        "transport": "spotify_web_api",
        "pairing_supported": runtime.settings.spotify_auth_configured,
        "paired": bool(getattr(client, "spotify_configured", False)),
        "token_source": token_source,
        "token_present": token_source != "none",
        "requested_scopes": requested_scopes,
        "required_feature_scopes": required_feature_scopes,
        "missing_required_scopes": missing_required_scopes,
        "scope_issue": scope_issue,
        "credential_owner": "local_bridge",
        "runtime_token_store": True,
        "token_secret_exposed": False,
        "setup_path": "/v1/auth/login",
        "disconnect_path": "/v1/auth/token",
    }


# How old the answers about the queue and the heart may be while the same song plays. A new song, list or order, and
# a display that wakes up, are always followed by a question. A song that somebody adds to the queue shows after this.
QUEUE_FRESH_SECONDS = 15.0
HEART_FRESH_SECONDS = 30.0


def is_due(asked_at: float | None, fresh_seconds: float, now: float) -> bool:
    return asked_at is None or now - asked_at >= fresh_seconds


async def regular_look(client: SpotifyClient) -> PlaybackSnapshot | None:
    """The player each time, and the rest only when it can have changed."""
    state = await client.playback_state()
    if state is None:
        return None
    known = runtime.broker.with_known_line(state)
    now = time.monotonic()
    if known is None:
        return await client.completed(state)
    around = runtime.broker.current_state
    beside = [track.get("id") for track in (around.next_track, around.previous_track) if track] if around is not None else []
    # A song that just came near has never been asked about, and the next skip may lead to it.
    ask_hearts = is_due(known.heart_asked_at, HEART_FRESH_SECONDS, now) or any(
        song and runtime.broker.hearts.of(song) is None for song in beside
    )
    if is_due(known.queue_asked_at, QUEUE_FRESH_SECONDS, now):
        state.item_saved, state.heart_asked_at = known.item_saved, known.heart_asked_at
        return await client.completed(state, heart=ask_hearts)
    if ask_hearts:
        known.item_saved = await client.ask_hearts(known)
        known.heart_asked_at = now if known.item_saved is not None else None
    return known


async def refresh_and_publish(
    client: SpotifyClient,
    *,
    follow_up_delays: tuple[float, ...] = (),
    force_publish: bool = False,
    wait: bool = False,
) -> bool:
    published = await runtime.broker.look(
        client.current_playback, force=force_publish, wait=wait, own_command=not wait
    )
    for delay in follow_up_delays:
        asyncio.create_task(delayed_refresh_and_publish(client, delay))
    return published


async def refresh_after_successful_command(
    client: SpotifyClient,
    *,
    follow_up_delays: tuple[float, ...] = (),
) -> bool:
    try:
        return await refresh_and_publish(client, follow_up_delays=follow_up_delays, force_publish=True)
    except Exception as exc:
        runtime.broker.mark_spotify_error(exc)
        return False


async def publish_rest_command_refresh_status(
    client: SpotifyClient,
    command_type: str,
    *,
    follow_up_delays: tuple[float, ...] = (),
    expected_playing: bool | None = None,
) -> bool:
    published_state = await refresh_after_successful_command(client, follow_up_delays=follow_up_delays)
    policy = mqtt_command_policy(command_type)
    metadata: dict[str, Any] = {
        "state_version": runtime.broker.version,
        "published_state": published_state,
        "state_refresh_ok": published_state,
        "state_publish_forced": True,
        "playback_affecting": policy.playback_affecting,
    }
    if expected_playing is not None:
        metadata["expected_playing"] = expected_playing
    if policy.playback_affecting:
        metadata["queue_status_published"] = published_state
        metadata["queue_status_source"] = "retained_state_adjacent_tracks"
    await publish_mqtt_status(
        command_type=command_type,
        command_ok=True,
        command_metadata=metadata,
    )
    return published_state


async def refresh_devices_after_successful_command(client: SpotifyClient) -> bool:
    try:
        await refresh_devices_and_publish(client)
        return True
    except Exception as exc:
        runtime.broker.mark_spotify_error(exc)
        return False


async def delayed_refresh_and_publish(client: SpotifyClient, delay_seconds: float) -> None:
    await asyncio.sleep(delay_seconds)
    try:
        await runtime.broker.look(client.current_playback)
    except Exception as exc:
        runtime.broker.mark_spotify_error(exc)


async def mqtt_knob_snapshot(version: int, state, force_publish: bool = False) -> dict[str, Any]:
    await scene.update_scene(state, force=force_publish)
    art_options = artwork.mqtt_art_options()
    context_name = await resolved_context_name(runtime.spotify, state, resolve_inline=False)
    snapshot = knob_snapshot(
        version=version,
        state=state,
        base_url=mqtt_base_url(),
        spotify_configured=runtime.spotify.spotify_configured,
        art_options=art_options,
        context_name=context_name,
        saved_of=runtime.broker.hearts.of,
    )
    artwork.annotate_mqtt_art(snapshot, state, art_options)
    await runtime.broker.publish_mqtt_retained(
        "control_state",
        mqtt_control_state(version, state, context_name=context_name),
        force=force_publish,
    )
    if not runtime.broker.command_is_running:  # The command sends its own.
        await (publish_mqtt_status(force_publish=True) if force_publish else publish_status_if_changed())
    artwork.schedule_mqtt_art_publish(runtime.spotify, state, art_options)
    return snapshot


def mqtt_knob_config() -> dict[str, Any]:
    art_options = artwork.mqtt_art_options()
    return mqtt_knob_config_payload(
        device_id=runtime.settings.mqtt_knob_device_id,
        qos=runtime.settings.mqtt_qos,
        topics=advertised_mqtt_topics(),
        base_url=mqtt_base_url(),
        art_options=art_options,
        build=runtime.bridge_build_info(),
        profile_registry=runtime.active_profile_registry(),
        cover_pictures=runtime.cover_pictures.enabled,
    )


def advertised_mqtt_topics() -> dict[str, str]:
    topics = runtime.broker.mqtt_topics() | {"freshness": background.freshness.topic}
    topics["scene"] = runtime.broker.mqtt_topic("scene")
    if not runtime.settings.mqtt_art_enabled:
        topics = {name: topic for name, topic in topics.items() if not name.startswith("art_")}
    return topics


def mqtt_control_state(version: int, state: PlaybackSnapshot | None, *, context_name: str | None = None) -> dict[str, Any]:
    return mqtt_control_state_payload(version, state, context_name=context_name)


def mqtt_base_url() -> str:
    if runtime.settings.public_base_url:
        return runtime.settings.public_base_url.rstrip("/")
    host = "localhost" if runtime.settings.host in {"0.0.0.0", "::"} else runtime.settings.host
    return f"http://{host}:{runtime.settings.port}"


def mqtt_status_payload(
    command_type: str | None = None,
    command_request_id: str | None = None,
    command_pending: bool | None = None,
    command_ok: bool | None = None,
    command_error: str | None = None,
    command_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    command_pulse = None
    if command_type:
        command_pulse = {
            "type": command_type,
            "completed_at": datetime.now(UTC).isoformat(),
        }
        if command_request_id:
            command_pulse["request_id"] = command_request_id
        if command_ok is not None:
            command_pulse["ok"] = command_ok
        if command_error:
            command_pulse["error"] = command_error
        if command_metadata:
            for key in (
                "phase",
                "ignored",
                "reason",
                "playback_affecting",
                "state_version",
                "published_state",
                "state_refresh_ok",
                "state_publish_forced",
                "queue_status_published",
                "queue_status_source",
                "device_refresh_ok",
                "published_devices",
                "track_saved",
                "state_confirmed",
                "confirmation_reason",
                "convergence_ms",
                "observed_playing",
                "observed_track_id",
                "observed_track_uri",
                "observed_device_id",
            ):
                if key in command_metadata:
                    command_pulse[key] = command_metadata[key]
    spotify_configured = bool(getattr(runtime.spotify, "spotify_configured", False))
    target = runtime.store.get_target_device()
    target_readiness = device_targets.effective_cached_target_readiness(target)
    status_target = target
    if target_readiness.get("source") == "active_playback_fallback":
        device = target_readiness.get("device") if isinstance(target_readiness.get("device"), dict) else {}
        resolved_device_id = device_targets.explicit_device_id(target_readiness.get("resolved_device_id"))
        if resolved_device_id:
            device_name = device.get("name") if isinstance(device.get("name"), str) else None
            status_target = TargetDevice(device_id=resolved_device_id, device_name=device_name)
    return status_payload(
        version=runtime.broker.version,
        spotify_configured=spotify_configured,
        last_poll_at=runtime.broker.last_poll_at,
        last_error=runtime.broker.last_spotify_error,
        current_state=runtime.broker.current_state,
        target=status_target,
        mqtt_connected=runtime.broker.mqtt_connected,
        command_pending=bool(runtime.broker.pending_mqtt_command) if command_pending is None else command_pending,
        command_pulse=command_pulse,
        target_readiness=target_readiness,
        direct_spotify=direct_spotify_status(runtime.spotify),
    )


# What the last `status` said, apart from its command.
_status_sent: str | None = None


def _without_command(payload: dict[str, Any]) -> str:
    left_out = ("version", "updated_at_ms", "hash", "last_poll_at", "last_command")
    basis = {key: value for key, value in payload.items() if key not in left_out}
    readiness = basis.get("target_readiness")
    if isinstance(readiness, dict):
        basis["target_readiness"] = {k: v for k, v in readiness.items() if k not in ("checked_at", "last_update_at")}
    return stable_hash(basis)


async def publish_status_if_changed() -> None:
    """Between commands. The word about the last command stays in the retained message until there is other news."""
    if _without_command(mqtt_status_payload()) != _status_sent:
        await publish_mqtt_status()


async def publish_mqtt_status(
    command_type: str | None = None,
    command_request_id: str | None = None,
    command_pending: bool | None = None,
    command_ok: bool | None = None,
    command_error: str | None = None,
    command_metadata: dict[str, Any] | None = None,
    force_publish: bool = False,
) -> None:
    global _status_sent
    payload = mqtt_status_payload(
        command_type=command_type,
        command_request_id=command_request_id,
        command_pending=command_pending,
        command_ok=command_ok,
        command_error=command_error,
        command_metadata=command_metadata,
    )
    _status_sent = _without_command(payload)
    await runtime.broker.publish_mqtt_retained("status", payload, force=force_publish)


async def refresh_devices_and_publish(client: SpotifyClient) -> dict[str, Any]:
    payload = await device_targets.build_devices_payload(client, request_id=None, offset=0, limit=10, refresh=True)
    await runtime.broker.publish_mqtt_retained("devices", payload)
    # A new speaker can change which short names are unique.
    await scene.publish_scene(runtime.broker.current_state)
    return payload


async def resolved_context_name(
    client: SpotifyClient,
    state,
    *,
    resolve_inline: bool,
) -> str | None:
    if state is None:
        return None
    context = playback_context_parts(state)
    if context["type"] != "playlist" or not context["id"]:
        return state.album
    if context["name"]:
        return context["name"]

    playlist_id = context["id"]
    cached_name = runtime.playlist_name_cache.get(playlist_id)
    if cached_name is not None:
        return cached_name

    if not client.spotify_configured:
        return None

    if resolve_inline:
        try:
            name = await runtime.playlist_name_cache.resolve_once(playlist_id, client.playlist_name)
            if name:
                await runtime.broker.publish_metadata_changed()
            return name
        except Exception as exc:
            runtime.broker.mark_spotify_error(exc)
            return None

    schedule_playlist_resolve(
        runtime.playlist_name_cache,
        playlist_id,
        client.playlist_name,
        runtime.broker.publish_metadata_changed,
        runtime.broker.mark_spotify_error,
    )
    return None
