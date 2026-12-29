"""Health and debug endpoints."""

import asyncio
import time
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from . import background, debug_page, device_targets, knob_state, runtime
from .clock import local_zone
from .journal import as_text, journal
from .mqtt_contract import mqtt_protocol_payload
from .security import SESSION_COOKIE, is_authorized, login, login_page, require_api_key
from .telemetry import DEFAULT_PERIODS_SECONDS, command_times, telemetry


router = APIRouter()


MQTT_DISCONNECT_GRACE_SECONDS = 300.0


@router.get("/health")
async def health() -> dict[str, Any]:
    target = runtime.store.get_target_device()
    consumer_active = runtime.has_active_consumers()
    consumers = runtime.broker.consumer_status(ttl_seconds=runtime.settings.active_consumer_ttl_seconds)
    mqtt_connection = runtime.broker.mqtt_connection_status()
    idle_explanation = background.consumer_idle_explanation(consumers)
    playback_lower_bound = background.poller.current_interval_seconds()
    background_lower_bound = background.devices_poller.current_interval_seconds()
    playlist_lower_bound = background.library_poller.current_interval_seconds()
    return {
        "ok": True,
        "spotify_configured": runtime.spotify.spotify_configured,
        "spotify_auth_configured": runtime.settings.spotify_auth_configured,
        "spotify_refresh_token_source": runtime.spotify.refresh_token_source,
        "build": runtime.bridge_build_info(),
        "direct_spotify": knob_state.direct_spotify_status(runtime.spotify),
        "mqtt_protocol": mqtt_protocol_payload(cover_pictures=runtime.cover_pictures.enabled),
        "backend_capabilities": runtime.backend_capabilities(),
        "mqtt_enabled": runtime.settings.mqtt_enabled,
        "mqtt_connected": mqtt_connection["connected"],
        "mqtt_connection": mqtt_connection,
        "state_version": runtime.broker.version,
        "last_spotify_error": runtime.broker.last_spotify_error,
        "last_poll_at": runtime.broker.last_poll_at,
        "active_device_name": runtime.broker.current_state.device_name if runtime.broker.current_state else None,
        "target_device_name": target.device_name if target else None,
        "target_device_id": target.device_id if target else None,
        "target_readiness": device_targets.cached_target_readiness(target),
        "playlist_name_cache": runtime.playlist_name_cache.status(),
        "art_cache": runtime.art_cache.status(),
        "cover_pictures": runtime.cover_pictures.status(),
        "consumers": consumers,
        "consumer_idle_explanation": idle_explanation,
        "rate_limit": runtime.spotify.rate_limit_statuses(
            {
                "playback": runtime.settings.poll_interval_seconds,
                "devices": runtime.settings.spotify_background_poll_interval_seconds,
                "playlists": runtime.settings.spotify_playlist_poll_interval_seconds,
                "library": runtime.settings.spotify_playlist_poll_interval_seconds,
                "commands": runtime.settings.poll_interval_seconds,
                "other": runtime.settings.poll_interval_seconds,
            }
        ),
        "polling": {
            "mode": "active" if consumer_active else "idle",
            "active_consumers_detected": consumer_active,
            "display": runtime.broker.viewer_display_state(),
            "playback_next_check_in_seconds": round(max(0.0, background.poller.next_check_in_seconds()), 1),
            "last_playback_check_at_ms": runtime.broker.last_playback_check_at_ms,
            "playback_active_interval_seconds": runtime.settings.poll_interval_seconds,
            "idle_interval_seconds": runtime.settings.spotify_idle_poll_interval_seconds,
            "background_active_interval_seconds": runtime.settings.spotify_background_poll_interval_seconds,
            "playlist_active_interval_seconds": runtime.settings.spotify_playlist_poll_interval_seconds,
            "playback_current_lower_bound_seconds": playback_lower_bound,
            "background_current_lower_bound_seconds": background_lower_bound,
            "playlist_current_lower_bound_seconds": playlist_lower_bound,
            "playback_effective_interval_seconds": max(playback_lower_bound, runtime.spotify.next_poll_interval(playback_lower_bound, group="playback")),
            "background_effective_interval_seconds": max(background_lower_bound, runtime.spotify.next_poll_interval(background_lower_bound, group="devices")),
            "playlist_effective_interval_seconds": max(playlist_lower_bound, runtime.spotify.next_poll_interval(playlist_lower_bound, group="playlists")),
        },
        "mqtt_topics": knob_state.advertised_mqtt_topics() if runtime.settings.mqtt_enabled else None,
        "mqtt_availability": runtime.broker.last_mqtt_availability if runtime.settings.mqtt_enabled else None,
        "mqtt_availability_at": runtime.broker.last_mqtt_availability_at if runtime.settings.mqtt_enabled else None,
        "mqtt_commands": runtime.broker.mqtt_command_status() if runtime.settings.mqtt_enabled else None,
        "command_times": command_times.summary(),
        "journal": await asyncio.to_thread(journal.status),
        "mqtt_retained": runtime.broker.retained_payload_status() if runtime.settings.mqtt_enabled else None,
    }


@router.get("/health/live")
async def liveness() -> JSONResponse:
    """Whether the bridge itself works. A Spotify outage is not the container's fault."""
    problems: list[str] = []
    if runtime.spotify.spotify_configured and not background.poller.alive:
        problems.append("playback_poller_stopped")
    if runtime.settings.mqtt_enabled and not runtime.broker.mqtt_connected:
        disconnected_at = runtime.broker.last_mqtt_disconnect_monotonic or runtime.STARTED_AT
        if time.monotonic() - disconnected_at > MQTT_DISCONNECT_GRACE_SECONDS:
            problems.append("mqtt_disconnected")
    return JSONResponse(status_code=503 if problems else 200, content={"ok": not problems, "problems": problems})


@router.get("/v1/debug/requests", dependencies=[Depends(require_api_key)])
async def debug_requests(limit: int = Query(default=100, ge=0, le=1000)) -> dict[str, Any]:
    return await asyncio.to_thread(telemetry.snapshot, recent_limit=limit)


@router.get("/v1/debug/events", dependencies=[Depends(require_api_key)])
async def debug_events(
    period: str = Query(default="1h"),
    kind: str | None = None,
    request_type: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        telemetry.events,
        period_label=period,
        kind=kind,
        request_type=request_type,
        limit=limit,
        offset=offset,
        periods_seconds=DEFAULT_PERIODS_SECONDS,
    )


@router.get("/v1/debug/journal", dependencies=[Depends(require_api_key)])
async def debug_journal(
    last: str = Query(default="1h", pattern=r"^\d{1,4}[mhd]$"),
    since: datetime | None = None,
    until: datetime | None = None,
    problems: bool = False,
    about: str | None = None,
    what: Annotated[list[str] | None, Query()] = None,
    contains: str | None = None,
    limit: int = Query(default=500, ge=1, le=20_000),
    form: Literal["text", "json"] = "text",
) -> Response:
    """What happened. Times without a zone are the local ones of the bridge."""
    zone = local_zone(runtime.settings.time_zone)
    until = as_local(until, zone) if until else datetime.now(UTC)
    unit = {"m": "minutes", "h": "hours", "d": "days"}[last[-1]]
    since = as_local(since, zone) if since else until - timedelta(**{unit: int(last[:-1])})
    entries = await asyncio.to_thread(
        journal.read, since, until, problems=problems, about_id=about, what=what or (), contains=contains, limit=limit
    )
    if form == "json":
        return JSONResponse({"journal": journal.status(), "entries": entries})
    return PlainTextResponse("".join(as_text(entry, zone) + "\n" for entry in entries))


def as_local(moment: datetime, zone: tzinfo) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=zone)


@router.get("/v1/debug/status", dependencies=[Depends(require_api_key)])
async def debug_status(limit: int = Query(default=50, ge=0, le=500)) -> dict[str, Any]:
    return {
        "health": await health(),
        "requests": await asyncio.to_thread(telemetry.snapshot, recent_limit=limit),
    }


@router.get("/debug", response_class=HTMLResponse)
async def debug_dashboard(request: Request) -> HTMLResponse:
    return HTMLResponse(debug_page.debug_dashboard_html()) if is_authorized(request) else login_page()


@router.post("/debug/login", include_in_schema=False)
async def debug_login(request: Request) -> Response:
    return await login(request)


@router.post("/debug/logout", include_in_schema=False)
async def debug_logout() -> Response:
    response = RedirectResponse("/debug", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response
