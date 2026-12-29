"""Pollers and everything that starts and stops with the application."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from . import artwork, command_flow, device_targets, knob_state, library_payloads, runtime, scene
from .broker import PeriodicPoller, StatePoller
from .freshness import FreshnessPublisher
from .home_assistant import HomeAssistantDiscovery
from .journal import WarningsToJournal, journal
from .security import warn_if_open
from .watchdog import Watchdog


logger = logging.getLogger(__name__)


def consumer_idle_explanation(consumer_status: dict[str, Any]) -> dict[str, Any]:
    websocket_count = int(consumer_status.get("websocket_count") or 0)
    ttl_seconds = float(consumer_status.get("ttl_seconds") or runtime.settings.active_consumer_ttl_seconds)
    last_activity_at = consumer_status.get("mqtt_last_activity_at")
    last_activity = consumer_status.get("mqtt_last_activity")
    mqtt_age_seconds = None
    if isinstance(last_activity_at, str):
        try:
            mqtt_age_seconds = (datetime.now(UTC) - datetime.fromisoformat(last_activity_at)).total_seconds()
        except ValueError:
            mqtt_age_seconds = None

    offline = isinstance(last_activity, dict) and last_activity.get("source") == "availability" and last_activity.get("online") is False
    if websocket_count > 0:
        reason = "websocket_connected"
    elif offline:
        reason = "mqtt_availability_offline"
    elif consumer_status.get("mqtt_active"):
        source = last_activity.get("source") if isinstance(last_activity, dict) else None
        if source == "command":
            reason = "recent_mqtt_command_activity"
        elif source == "request":
            reason = "recent_mqtt_request_activity"
        elif source == "availability":
            reason = "recent_mqtt_availability"
        else:
            reason = "recent_mqtt_activity"
    elif last_activity_at is None:
        reason = "no_websocket_or_mqtt_activity"
    elif mqtt_age_seconds is None:
        reason = "invalid_mqtt_activity_timestamp"
    else:
        reason = "mqtt_activity_expired"

    return {
        "active": bool(consumer_status.get("active")),
        "reason": reason,
        "websocket_count": websocket_count,
        "mqtt_active": bool(consumer_status.get("mqtt_active")),
        "mqtt_last_activity_at": last_activity_at,
        "mqtt_last_activity_source": last_activity.get("source") if isinstance(last_activity, dict) else None,
        "mqtt_last_activity_age_seconds": mqtt_age_seconds,
        "mqtt_ttl_seconds": ttl_seconds,
        "mqtt_offline": offline,
    }


def after_poll() -> None:
    freshness.tick()
    if runtime.broker.playback_check_ok and not runtime.broker.command_is_running:
        # The state is sent only when it changed, and then the status with it.
        runtime.broker.run_in_background(knob_state.publish_status_if_changed())


def display_woke() -> None:
    runtime.broker.line_is_old()
    poller.request_immediate_check()


poller = StatePoller(
    lambda: knob_state.regular_look(runtime.spotify),
    runtime.broker,
    runtime.settings.poll_interval_seconds,
    interval_strategy=lambda interval: runtime.spotify.next_poll_interval(interval, group="playback"),
    idle_interval_seconds=runtime.settings.spotify_idle_poll_interval_seconds,
    active_strategy=runtime.has_active_consumers,
    track_end_refresh_padding_seconds=runtime.settings.spotify_track_end_refresh_padding_seconds,
    display_strategy=runtime.broker.viewer_display_state,
    quiet_max_interval_seconds=runtime.settings.spotify_quiet_poll_max_interval_seconds,
    display_off_interval_seconds=runtime.settings.spotify_display_off_poll_interval_seconds,
    on_poll_settled=lambda: after_poll(),
)
devices_poller = PeriodicPoller(
    lambda: knob_state.refresh_devices_and_publish(runtime.spotify),
    runtime.settings.spotify_background_poll_interval_seconds,
    error_handler=runtime.broker.mark_spotify_error,
    interval_strategy=lambda interval: runtime.spotify.next_poll_interval(interval, group="devices"),
    idle_interval_seconds=runtime.settings.spotify_idle_poll_interval_seconds,
    active_strategy=runtime.has_active_consumers,
    display_strategy=runtime.broker.viewer_display_state,
    quiet_max_interval_seconds=runtime.settings.spotify_quiet_devices_poll_max_interval_seconds,
)
library_poller = PeriodicPoller(
    lambda: library_payloads.refresh_library_and_publish(runtime.spotify),
    runtime.settings.spotify_playlist_poll_interval_seconds,
    error_handler=runtime.broker.mark_spotify_error,
    interval_strategy=lambda interval: runtime.spotify.next_poll_interval(interval, group="playlists"),
    idle_interval_seconds=runtime.settings.spotify_idle_poll_interval_seconds,
    active_strategy=runtime.has_active_consumers,
)
runtime.broker.set_display_active_handler(display_woke)
freshness = FreshnessPublisher(
    runtime.broker,
    next_check_seconds=poller.next_check_in_seconds,
    knob_online=lambda: runtime.broker.mqtt_availability_is_active(ttl_seconds=runtime.settings.active_consumer_ttl_seconds),
)
home_assistant = HomeAssistantDiscovery(
    runtime.settings,
    runtime.broker,
    runtime.store,
    spotify_configured=lambda: runtime.spotify.spotify_configured,
    build_commit=lambda: str(runtime.bridge_build_info()["commit"]),
)


# A new connection from a new process can help once. When the server is really away, ending does not bring it back.
MQTT_LOST_SECONDS = 15 * 60.0


def problem_that_a_restart_solves() -> str | None:
    if runtime.spotify.spotify_configured and not poller.alive:
        return "playback_poller_stopped"
    broker = runtime.broker
    lost_at = broker.last_mqtt_disconnect_monotonic
    if (
        runtime.settings.mqtt_enabled
        and not broker.mqtt_connected
        and broker.last_mqtt_connect_at is not None  # Otherwise a server that is away would restart the bridge for ever.
        and lost_at is not None
        and time.monotonic() - lost_at > MQTT_LOST_SECONDS
    ):
        return "mqtt_disconnected"
    return None


watchdog = Watchdog(problem_that_a_restart_solves)


LOGGERS = ("app", "uvicorn.error")
warnings_to_journal = WarningsToJournal(logging.WARNING)


def start_journal() -> None:
    settings = runtime.settings
    journal.start(Path(settings.data_path).with_name("journal"), days=settings.journal_days, most_bytes=settings.journal_max_bytes)
    for name in LOGGERS:
        logging.getLogger(name).addHandler(warnings_to_journal)
    target = runtime.store.get_target_device()
    journal.record("started", build=runtime.bridge_build_info()["commit"], chosen=target.model_dump() if target else None)


def stop_journal() -> None:
    journal.record("stopped")
    for name in LOGGERS:
        logging.getLogger(name).removeHandler(warnings_to_journal)
    journal.stop()


@asynccontextmanager
async def lifespan(_: FastAPI):
    start_journal()
    runtime.broker.set_mqtt_snapshot_factory(knob_state.mqtt_knob_snapshot)
    runtime.broker.set_mqtt_config_factory(knob_state.mqtt_knob_config)
    runtime.broker.set_mqtt_command_handler(command_flow.handle_mqtt_command)
    runtime.broker.set_mqtt_request_handler(command_flow.handle_mqtt_request)
    runtime.broker.add_mqtt_topic_handler(runtime.settings.effective_speaker_suggestion_topic, handle_speaker_suggestion)
    runtime.broker.add_mqtt_connect_hook(artwork.clear_unused_mqtt_art)
    runtime.broker.set_older_tracks_loader(runtime.spotify.older_tracks)
    runtime.broker.set_edition_lookup(runtime.spotify.playable_track, allowed=runtime.spotify.may_ask_extras)
    runtime.spotify.as_announced = runtime.broker.editions.as_announced
    runtime.spotify.hearts = runtime.broker.hearts
    runtime.broker.context_starts.version_of = library_payloads.playlist_version
    runtime.broker.set_playback_observer(runtime.recent_playlists.observe)
    runtime.cover_pictures.set_ready_handler(scene.pictures_changed)
    home_assistant.register()
    warn_if_open(runtime.settings)
    runtime.learned.start()
    await runtime.broker.start()
    announcements = asyncio.create_task(run_announcements()) if runtime.settings.mqtt_enabled else None
    if runtime.spotify.spotify_configured:
        poller.start()
        devices_poller.start()
        library_poller.start()
    if runtime.settings.restart_when_unhealthy:
        watchdog.start()
    yield
    watchdog.stop()
    if announcements is not None:
        announcements.cancel()
    await library_poller.stop()
    await runtime.learned.stop()
    await devices_poller.stop()
    await poller.stop()
    await runtime.cover_pictures.stop()
    await runtime.broker.stop()
    await runtime.spotify.close()
    stop_journal()


async def run_announcements() -> None:
    """Send the time-based messages: the freshness heartbeat and the Home Assistant health state."""
    while True:
        await asyncio.sleep(1)
        freshness.tick()
        home_assistant.tick()
        try:
            await library_payloads.update_order()
        except Exception:
            logger.exception("Could not send the new order of the playlists")


async def handle_speaker_suggestion(payload: str, _retained: bool) -> None:
    # Republish from the cache: a hint about a room is no reason to ask Spotify again.
    if runtime.speaker_suggestion.update(payload) and device_targets.cached_devices is not None:
        devices = await device_targets.build_devices_payload(runtime.spotify, request_id=None, offset=0, limit=10)
        await runtime.broker.publish_mqtt_retained("devices", devices)
