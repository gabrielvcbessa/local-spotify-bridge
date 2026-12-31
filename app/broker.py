import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import WebSocket

from .config import Settings
from .context_starts import ContextStarts, starts_again, with_start
from .editions import Editions, is_episode
from .errors import FAILED, INVALID_PAYLOAD, error_code_for_exception, error_envelope, exception_envelope
from .hearts import Hearts, neighbours
from .journal import about, journal, readable
from .late_volume import LateVolume
from .models import PlaybackSnapshot, StateEnvelope
from .play_history import (
    TRACK_END_MS,
    PlayHistory,
    is_first,
    is_track,
    playback_context,
    playback_ended,
    playback_track_changed,
    track_preview_from_snapshot,
)
from .telemetry import CommandClock, command_times, note_command_step, running_command, telemetry

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - dependency is present in package installs
    mqtt = None


logger = logging.getLogger(__name__)
SWITCHES = ("play", "pause")


def knob_view(availability: dict[str, Any]) -> dict[str, Any]:
    """Without what is different in every heartbeat."""
    return {key: value for key, value in availability.items() if key not in ("uptime_ms", "reason")}


def player_view(state: PlaybackSnapshot | None) -> dict[str, Any] | str:
    """For the journal: what Spotify says, before the bridge corrects or holds anything."""
    if state is None:
        return "nothing plays"
    context = playback_context(state)
    return {
        "playing": state.is_playing, "song": state.title, "song_id": state.item_id, "speaker": state.device_name,
        "speaker_id": state.device_id, "speaker_active": state.device_is_active, "volume": state.device_volume_percent,
        "volume_possible": state.volume_control_supported, "shuffle": state.shuffle_state, "smart_shuffle": state.smart_shuffle,
        "repeat": state.repeat_state, "shuffle_locked": state.shuffle_locked, "repeat_locked": state.repeat_locked,
        "from": context["uri"],
    }


def states_are_meaningfully_different(
    previous: PlaybackSnapshot | None,
    current: PlaybackSnapshot | None,
    *,
    progress_drift_ms: int,
) -> bool:
    if previous is None or current is None:
        return previous is not current

    comparable_fields = (
        "is_playing",
        "item_id",
        "item_uri",
        "item_saved",
        "title",
        "device_id",
        "device_is_active",
        "device_volume_percent",
        "volume_control_supported",
        "shuffle_state",
        "smart_shuffle",
        "repeat_state",
        "shuffle_locked",
        "repeat_locked",
        "next_track",
        "previous_track",
        "upcoming",
    )
    for name in comparable_fields:
        if getattr(previous, name) != getattr(current, name):
            return True

    if previous.progress_ms is None or current.progress_ms is None:
        return previous.progress_ms != current.progress_ms

    return abs(previous.progress_ms - current.progress_ms) > progress_drift_ms


def mqtt_activity_payload_summary(payload: str) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "payload_bytes": len(payload.encode()),
        "payload_sha256_12": hashlib.sha256(payload.encode()).hexdigest()[:12],
        "json_valid": False,
        "json_object": False,
    }
    try:
        message = json.loads(payload)
    except json.JSONDecodeError:
        return summary

    summary["json_valid"] = True
    if not isinstance(message, dict):
        return summary

    summary["json_object"] = True
    message_type = message.get("type")
    request_id = message.get("request_id")
    if isinstance(message_type, str):
        summary["type"] = message_type
    if isinstance(request_id, str):
        summary["request_id"] = request_id
    return summary


# The knob wants an answer within four seconds. This leaves time for both ways over Wi-Fi.
COMMAND_RESULT_DEADLINE_SECONDS = 3.8


@dataclass
class _CommandReply:
    accepted: bool = False
    sent: bool = False
    # Sends the answer "accepted, not confirmed", for a knob that understands it.
    tell_accepted: Callable[[], Awaitable[None]] | None = None


@dataclass(eq=False)
class _WaitingCommand:
    type: str | None
    request_id: str | None
    arrived_at: float = field(default_factory=time.monotonic)
    # The value of a "volume_set", and whether Spotify has taken it before the command's turn.
    volume: int | None = None
    sent_ahead: bool = False


@dataclass
class _Settled:
    """What a command changed, on which speaker, until no answer from before it can come any more."""

    old: Any
    new: Any
    device_id: str | None
    until: float


SKIP_COMMANDS = ("next", "previous")
# These start the music, also when it was paused.
STARTING_COMMANDS = {"play", *SKIP_COMMANDS, "select_source", "play_library_item", "play_last"}
LINE_FIELDS = ("next_track", "upcoming", "queue_known", "queue_left", "queue_codes", "queue_fits", "queue_asked_at", "heart_asked_at")
# What a command changes in the state. Only this can be older than the command in a late answer.
FIELD_OF_COMMAND = {
    "volume_set": "device_volume_percent",
    "play": "is_playing",
    "pause": "is_playing",
    "play_pause": "is_playing",
    "shuffle_set": "shuffle_state",
    "repeat_set": "repeat_state",
}
# Spotify can still name the old value for a moment after it has named the new one.
OLD_ANSWER_SECONDS = 3.0
# Somebody who asks for a fresh state waits this long for the end of a running command.
LOOK_WAITS_SECONDS = 4.0
# Longer than any check after a skip. Only a fault could leave the state held for that long.
STATE_HELD_LIMIT_SECONDS = 40.0


# Per task, so that a REST command running at the same time cannot speak for an MQTT command.
_command_reply: ContextVar[_CommandReply | None] = ContextVar("command_reply", default=None)

# Requests the knob sends by itself, also with a dark display. It names the reason in the request id:
# "<device>-<reason>-<nonce>-<number>".
_BACKGROUND_REQUEST_REASONS = ("-reconcile-", "-boot-refresh-")


def is_background_request(summary: dict[str, Any]) -> bool:
    if summary.get("type") == "library_root":
        return True
    request_id = summary.get("request_id") or ""
    return summary.get("type") == "refresh" and any(reason in request_id for reason in _BACKGROUND_REQUEST_REASONS)


class ConnectionBroker:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._websockets: set[WebSocket] = set()
        self._mqtt_client = None
        self._mqtt_loop: asyncio.AbstractEventLoop | None = None
        self._mqtt_snapshot_factory: Callable[[int, PlaybackSnapshot | None, bool], Awaitable[dict[str, Any]]] | None = None
        self._mqtt_config_factory: Callable[[], dict[str, Any]] | None = None
        self._mqtt_command_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
        self._mqtt_request_handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
        self._mqtt_command_lock = asyncio.Lock()
        # Those that wait for the lock, in the order in which they get it.
        self._waiting_commands: list[_WaitingCommand] = []
        self._running_command: _WaitingCommand | None = None
        self._command_arrived = asyncio.Event()
        self._state_held_until = 0.0
        # Goes up with every command, so that a look at the player can tell whether it is older than one.
        self.command_generation = 0
        self._commands_running = 0
        self._settled: dict[str, _Settled] = {}
        self.volume = LateVolume(clock=lambda: self._clock())
        # The last state whose queue Spotify told, as it came.
        self._line: PlaybackSnapshot | None = None
        self._songs_left_behind: tuple[frozenset[str], float] = (frozenset(), 0.0)
        self.hearts = Hearts()
        self.hearts.around = lambda: self.current_state
        self._hearts_sent: list[bool | None] = []
        self._clock = time.monotonic
        # The place in the song that was sent last, and when.
        self._sent_progress: tuple[int | None, float] | None = None
        self._mqtt_command_generation = 0
        self._latest_volume_generation = 0
        self._version = 0
        self.current_state: PlaybackSnapshot | None = None
        self._state_initialized = False
        self.last_poll_at: str | None = None
        self.last_spotify_error: str | None = None
        self.last_mqtt_availability: dict[str, Any] | None = None
        self.last_mqtt_availability_at: str | None = None
        self.last_mqtt_activity: dict[str, Any] | None = None
        self.last_mqtt_activity_at: str | None = None
        self.last_mqtt_connect_at: str | None = None
        self.last_mqtt_disconnect_at: str | None = None
        self.last_mqtt_disconnect_reason: str | None = None
        self.mqtt_connected = False
        self.last_mqtt_command: dict[str, Any] | None = None
        self.last_mqtt_command_at: str | None = None
        self.last_mqtt_command_result: dict[str, Any] | None = None
        self.last_mqtt_command_result_at: str | None = None
        self.pending_mqtt_command: dict[str, Any] | None = None
        self.pending_mqtt_command_at: str | None = None
        self.pending_mqtt_command_count = 0
        self._mqtt_command_results_by_request_id: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._mqtt_request_results_by_request_id: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._mqtt_rpc_history: deque[dict[str, Any]] = deque(maxlen=64)
        self._mqtt_payload_fingerprints: dict[str, str] = {}
        # The last retained message of each topic, for a server that forgot it or never got it.
        self._mqtt_retained: dict[str, str | bytes] = {}
        self._was_connected = False
        self._mqtt_retained_payloads: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._forward_transition_expected_until = 0.0
        self._back_transition_expected_until = 0.0
        self.context_starts = ContextStarts()
        # The skips of the last burst, until their song is there.
        self._skip_steps: tuple[str, ...] = ()
        self._skip_steps_until = 0.0
        self._history = PlayHistory()
        self.editions = Editions()
        self.hearts.other_ids = self.editions.other_ids
        self._edition_lookup: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None
        self._edition_lookup_allowed: Callable[[], bool] = lambda: True
        self._edition_asked: str | None = None
        self._older_tracks_loader: Callable[[PlaybackSnapshot], Awaitable[list[dict[str, Any]]]] | None = None
        self.current_state_at_monotonic: float | None = None
        self._lock = asyncio.Lock()
        self._mqtt_topic_handlers: dict[str, Callable[[str, bool], Awaitable[None]]] = {}
        self._background_tasks: set[asyncio.Future[None]] = set()
        self._mqtt_connect_hooks: list[Callable[[], Awaitable[None]]] = []
        self._mqtt_last_will: tuple[str, str] | None = None
        self._playback_observer: Callable[[PlaybackSnapshot | None], None] | None = None
        self._display_active_handler: Callable[[], None] | None = None
        self._knob_used_since_availability = False
        self.last_mqtt_disconnect_monotonic: float | None = None
        self.last_error_code: str | None = None
        self.last_playback_check_at_ms: int | None = None
        self.last_playback_check_monotonic: float | None = None
        self.playback_check_ok: bool | None = None

    def set_mqtt_snapshot_factory(
        self,
        factory: Callable[[int, PlaybackSnapshot | None, bool], Awaitable[dict[str, Any]]],
    ) -> None:
        self._mqtt_snapshot_factory = factory

    def set_mqtt_config_factory(self, factory: Callable[[], dict[str, Any]]) -> None:
        self._mqtt_config_factory = factory

    def set_mqtt_command_handler(
        self,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]],
    ) -> None:
        self._mqtt_command_handler = handler

    def set_mqtt_request_handler(
        self,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]],
    ) -> None:
        self._mqtt_request_handler = handler

    def add_mqtt_topic_handler(
        self,
        topic: str,
        handler: Callable[[str, bool], Awaitable[None]],
    ) -> None:
        """Subscribe to one more topic. The handler gets the payload and whether it was retained."""
        self._mqtt_topic_handlers[topic] = handler

    def add_mqtt_connect_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Run a coroutine on the event loop after every successful broker connection."""
        self._mqtt_connect_hooks.append(hook)

    def set_mqtt_last_will(self, topic: str, payload: str) -> None:
        self._mqtt_last_will = (topic, payload)

    def set_playback_observer(self, observer: Callable[[PlaybackSnapshot | None], None]) -> None:
        """Called with each state from Spotify, also when nothing changed. It runs before the state is sent."""
        self._playback_observer = observer

    def set_display_active_handler(self, handler: Callable[[], None]) -> None:
        self._display_active_handler = handler

    def set_edition_lookup(
        self, lookup: Callable[[str], Awaitable[dict[str, Any] | None]], *, allowed: Callable[[], bool]
    ) -> None:
        self._edition_lookup, self._edition_lookup_allowed = lookup, allowed

    def set_older_tracks_loader(
        self, loader: Callable[[PlaybackSnapshot], Awaitable[list[dict[str, Any]]]] | None
    ) -> None:
        """Called once after a start, for the songs that played before the bridge was there."""
        self._older_tracks_loader = loader

    async def start(self) -> None:
        if not self._settings.mqtt_enabled:
            return
        if mqtt is None:
            raise RuntimeError("paho-mqtt is required when MQTT_ENABLED=true.")

        self._mqtt_loop = asyncio.get_running_loop()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if self._settings.mqtt_username:
            client.username_pw_set(self._settings.mqtt_username, self._settings.mqtt_password or None)
        client.on_connect = self._on_mqtt_connect
        client.on_disconnect = self._on_mqtt_disconnect
        client.on_message = self._on_mqtt_message
        if self._mqtt_last_will is not None:
            will_topic, will_payload = self._mqtt_last_will
            client.will_set(will_topic, will_payload, qos=self._settings.mqtt_qos, retain=True)
        client.connect(self._settings.mqtt_host, self._settings.mqtt_port, 60)
        client.loop_start()
        self._mqtt_client = client
        self._mqtt_payload_fingerprints = {}
        self._mqtt_retained = {}
        self._was_connected = False
        await self.publish_mqtt_config()

    async def stop(self) -> None:
        if self._mqtt_client is not None:
            if self._mqtt_last_will is not None and self.mqtt_connected:
                # A clean disconnect discards the last will, so say goodbye explicitly.
                will_topic, will_payload = self._mqtt_last_will
                message = self._mqtt_client.publish(will_topic, will_payload, qos=self._settings.mqtt_qos, retain=True)
                try:
                    await asyncio.to_thread(message.wait_for_publish, 2)
                except (RuntimeError, ValueError):
                    pass
            # Disconnect first: with an unanswered message, the network thread only ends after that.
            self._mqtt_client.disconnect()
            stopping = asyncio.create_task(asyncio.to_thread(self._mqtt_client.loop_stop))
            await asyncio.wait({stopping}, timeout=3)
            self._mqtt_client = None
            self._mqtt_loop = None
            self.mqtt_connected = False

    @property
    def version(self) -> int:
        return self._version

    @property
    def websocket_count(self) -> int:
        return len(self._websockets)

    def has_active_consumers(self, *, ttl_seconds: float) -> bool:
        if self.websocket_count > 0:
            return True
        return self.mqtt_availability_is_active(ttl_seconds=ttl_seconds)

    def mark_mqtt_activity(self, *, source: str, payload: dict[str, Any] | None = None) -> None:
        self.last_mqtt_activity_at = datetime.now(UTC).isoformat()
        self.last_mqtt_activity = {"source": source, **(payload or {})}

    def mark_mqtt_command_received(self, payload: dict[str, Any]) -> None:
        self.last_mqtt_command_at = datetime.now(UTC).isoformat()
        command_type = payload.get("type")
        self.last_mqtt_command = {
            "type": command_type if isinstance(command_type, str) else None,
            "request_id": payload.get("request_id"),
        }

    def mark_mqtt_command_pending(self, payload: dict[str, Any]) -> None:
        self.pending_mqtt_command_at = datetime.now(UTC).isoformat()
        command_type = payload.get("type")
        self.pending_mqtt_command = {
            "type": command_type if isinstance(command_type, str) else None,
            "request_id": payload.get("request_id"),
        }
        self.pending_mqtt_command_count += 1

    def clear_mqtt_command_pending(self) -> None:
        self.pending_mqtt_command = None
        self.pending_mqtt_command_at = None

    def mark_mqtt_command_result(self, response: dict[str, Any]) -> None:
        self.last_mqtt_command_result_at = datetime.now(UTC).isoformat()
        self.last_mqtt_command_result = {
            "ok": response.get("ok"),
            "command": response.get("command"),
            "request_id": response.get("request_id"),
            "error": response.get("error"),
            "error_envelope": response.get("error_envelope"),
            "state_version": response.get("state_version"),
            "published_state": response.get("published_state"),
            "state_refresh_ok": response.get("state_refresh_ok"),
            "state_publish_forced": response.get("state_publish_forced"),
            "queue_status_published": response.get("queue_status_published"),
            "queue_status_source": response.get("queue_status_source"),
            "device_refresh_ok": response.get("device_refresh_ok"),
            "published_devices": response.get("published_devices"),
            "playback_affecting": response.get("playback_affecting"),
            "phase": response.get("phase"),
            "state_confirmed": response.get("state_confirmed"),
            "confirmation_reason": response.get("confirmation_reason"),
            "convergence_ms": response.get("convergence_ms"),
            "observed_playing": response.get("observed_playing"),
            "observed_track_id": response.get("observed_track_id"),
            "observed_track_uri": response.get("observed_track_uri"),
            "observed_device_id": response.get("observed_device_id"),
            "ignored": response.get("ignored"),
            "reason": response.get("reason"),
            "idempotent_replay": response.get("idempotent_replay"),
            "received_at": response.get("received_at"),
            "completed_at": response.get("completed_at"),
            "latency_ms": response.get("latency_ms"),
        }

    def mark_mqtt_rpc_history(self, *, label: str, payload: dict[str, Any] | None, response: dict[str, Any]) -> None:
        self._mqtt_rpc_history.appendleft(
            {
                "label": label,
                "type": payload.get("type") if isinstance(payload, dict) else response.get(label),
                "request_id": response.get("request_id") if response.get("request_id") is not None else (payload or {}).get("request_id"),
                "ok": response.get("ok"),
                "error": response.get("error"),
                "error_envelope": response.get("error_envelope"),
                "state_version": response.get("state_version"),
                "published_state": response.get("published_state"),
                "state_refresh_ok": response.get("state_refresh_ok"),
                "state_publish_forced": response.get("state_publish_forced"),
                "queue_status_published": response.get("queue_status_published"),
                "queue_status_source": response.get("queue_status_source"),
                "device_refresh_ok": response.get("device_refresh_ok"),
                "published_devices": response.get("published_devices"),
                "playback_affecting": response.get("playback_affecting"),
                "phase": response.get("phase"),
                "state_confirmed": response.get("state_confirmed"),
                "confirmation_reason": response.get("confirmation_reason"),
                "convergence_ms": response.get("convergence_ms"),
                "observed_playing": response.get("observed_playing"),
                "observed_track_id": response.get("observed_track_id"),
                "observed_track_uri": response.get("observed_track_uri"),
                "observed_device_id": response.get("observed_device_id"),
                "ignored": response.get("ignored"),
                "reason": response.get("reason"),
                "published_topic": response.get("published_topic"),
                "published_version": response.get("published_version"),
                "idempotent_replay": response.get("idempotent_replay"),
                "received_at": response.get("received_at"),
                "completed_at": response.get("completed_at"),
                "latency_ms": response.get("latency_ms"),
            }
        )

    def _mqtt_rpc_cache(self, label: str) -> OrderedDict[str, dict[str, Any]]:
        return self._mqtt_request_results_by_request_id if label == "request" else self._mqtt_command_results_by_request_id

    def cached_mqtt_rpc_result(self, label: str, request_id: Any) -> dict[str, Any] | None:
        if not isinstance(request_id, str) or not request_id:
            return None
        cache = self._mqtt_rpc_cache(label)
        cached = cache.get(request_id)
        if cached is None:
            return None
        cache.move_to_end(request_id)
        replay = dict(cached)
        replay["idempotent_replay"] = True
        return replay

    def remember_mqtt_rpc_result(self, label: str, response: dict[str, Any]) -> None:
        request_id = response.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            return
        cache = self._mqtt_rpc_cache(label)
        cache[request_id] = dict(response)
        cache.move_to_end(request_id)
        while len(cache) > 128:
            cache.popitem(last=False)

    def cached_mqtt_command_result(self, request_id: Any) -> dict[str, Any] | None:
        return self.cached_mqtt_rpc_result("command", request_id)

    def remember_mqtt_command_result(self, response: dict[str, Any]) -> None:
        self.remember_mqtt_rpc_result("command", response)

    def mqtt_availability_is_active(self, *, ttl_seconds: float) -> bool:
        if self.last_mqtt_activity_at is None:
            return False
        if (
            isinstance(self.last_mqtt_activity, dict)
            and self.last_mqtt_activity.get("source") == "availability"
            and self.last_mqtt_activity.get("online") is False
        ):
            return False
        try:
            last_seen = datetime.fromisoformat(self.last_mqtt_activity_at)
        except ValueError:
            return False
        return (datetime.now(UTC) - last_seen).total_seconds() <= ttl_seconds

    def knob_display_state(self) -> str:
        """What the knob last said about its display: "active", "dim" or "off".

        Firmware without the field, and a knob that never reported, count as "active" so that they
        keep the polling speed they always had.
        """
        if self._knob_used_since_availability:
            # Somebody is using the knob, even if the message about its display got lost.
            return "active"
        availability = self.last_mqtt_availability
        if not isinstance(availability, dict):
            return "active"
        if availability.get("online") is False:
            activity = self.last_mqtt_activity or {}
            return "off" if activity.get("source") == "availability" else "active"
        display = availability.get("display")
        return display if display in {"dim", "off"} else "active"

    def viewer_display_state(self) -> str:
        """Like knob_display_state, but a connected WebSocket client is always looking."""
        return "active" if self.websocket_count > 0 else self.knob_display_state()

    def consumer_status(self, *, ttl_seconds: float) -> dict[str, Any]:
        mqtt_active = self.mqtt_availability_is_active(ttl_seconds=ttl_seconds)
        websocket_count = self.websocket_count
        return {
            "active": websocket_count > 0 or mqtt_active,
            "websocket_count": websocket_count,
            "mqtt_active": mqtt_active,
            "mqtt_last_seen_at": self.last_mqtt_availability_at,
            "mqtt_last_activity_at": self.last_mqtt_activity_at,
            "mqtt_last_activity": self.last_mqtt_activity,
            "ttl_seconds": ttl_seconds,
        }

    def mqtt_connection_status(self) -> dict[str, Any]:
        return {
            "enabled": self._settings.mqtt_enabled,
            "client_configured": self._mqtt_client is not None,
            "connected": self.mqtt_connected,
            "last_connect_at": self.last_mqtt_connect_at,
            "last_disconnect_at": self.last_mqtt_disconnect_at,
            "last_disconnect_reason": self.last_mqtt_disconnect_reason,
        }

    def retained_payload_status(self) -> list[dict[str, Any]]:
        return list(self._mqtt_retained_payloads.values())

    def mqtt_command_status(self) -> dict[str, Any]:
        return {
            "last_command_at": self.last_mqtt_command_at,
            "last_command": self.last_mqtt_command,
            "last_result_at": self.last_mqtt_command_result_at,
            "last_result": self.last_mqtt_command_result,
            "pending_command_at": self.pending_mqtt_command_at,
            "pending_command": self.pending_mqtt_command,
            "pending_command_count": self.pending_mqtt_command_count,
            "cached_result_count": len(self._mqtt_command_results_by_request_id),
            "cached_request_result_count": len(self._mqtt_request_results_by_request_id),
            "recent": list(self._mqtt_rpc_history)[:20],
        }

    async def add_websocket(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._websockets.add(websocket)
            envelope = StateEnvelope(event="snapshot", state=self.current_state, version=self._version)
        await websocket.send_json(envelope.model_dump(mode="json"))

    async def remove_websocket(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._websockets.discard(websocket)

    @contextmanager
    def command_runs(self) -> Iterator[None]:
        """Around every command that changes the playback. Looks from before it do not count any more."""
        self.command_generation += 1
        self._commands_running += 1
        try:
            yield
        finally:
            self._commands_running -= 1

    async def look(
        self,
        fetch: Callable[[], Awaitable[PlaybackSnapshot | None]],
        *,
        force: bool = False,
        wait: bool = False,
        own_command: bool = False,
    ) -> bool:
        """Ask for the state and publish it, unless a command ran meanwhile: its own check knows better.

        `wait` is for somebody who asked for a fresh state: it comes after the command. `own_command` is for the
        check that belongs to a command itself.
        """
        until = time.monotonic() + LOOK_WAITS_SECONDS
        allowed = 1 if own_command else 0

        def busy() -> bool:
            return self._commands_running > allowed or (self.state_held and not own_command)

        while True:
            while wait and busy() and time.monotonic() < until:
                await asyncio.sleep(0.05)
            if busy():
                return False
            generation = self.command_generation
            state = await fetch()
            if generation == self.command_generation and not self._is_song_left_behind(state):
                return await self.publish_if_changed(state, force=force)
            if not wait or time.monotonic() >= until:
                return False
            await asyncio.sleep(0.05)

    def command_begins(self, command_type: str) -> None:
        """What an earlier command set does not hold against this one."""
        self._settled.pop(FIELD_OF_COMMAND.get(command_type, ""), None)
        if command_type in STARTING_COMMANDS:
            self._settled.pop("is_playing", None)
        if command_type not in FIELD_OF_COMMAND:
            self._songs_left_behind = (frozenset(), 0.0)

    def forget_settled(self) -> None:
        self._settled.clear()
        self.volume.end()
        self._songs_left_behind = (frozenset(), 0.0)

    def command_settled(self, command_type: str, before: PlaybackSnapshot | None, after: PlaybackSnapshot | None) -> None:
        """The player has named the new value. For a moment the old one is only an old answer. `volume` has its own way."""
        field = FIELD_OF_COMMAND.get(command_type)
        if field is None or command_type == "volume_set" or before is None or after is None or before.device_id != after.device_id:
            return
        old, new = getattr(before, field), getattr(after, field)
        if old != new:
            self._settled[field] = _Settled(old, new, after.device_id, self._clock() + OLD_ANSWER_SECONDS)

    async def set_heart(self, track_id: str, saved: bool, *, hold: bool = True) -> None:
        """Show at once that this song is liked, or is not. With `hold`, an older answer does not change it back."""
        if hold:
            self.hearts.hold(track_id, saved)
        else:
            self.hearts.let_go(track_id, saved)
        state = self.current_state
        if state is None:
            return
        if state.item_id == track_id and state.item_saved is not saved:
            await self.amend({"item_saved": saved})
        elif self._neighbour_hearts(state) != self._hearts_sent:
            await self.amend({})

    def _neighbour_hearts(self, state: PlaybackSnapshot | None) -> list[bool | None]:
        return [self.hearts.of(song) for song in neighbours(state)]

    async def amend(self, update: dict[str, Any], *, force: bool = False) -> None:
        """Publish the known state with something that is known better, without a look at the player."""
        state = self.as_of_now()
        if state is None:
            return
        self.current_state = state.model_copy(update=update)
        self.current_state_at_monotonic = time.monotonic()
        self._version += 1
        await self.publish("playback.changed", self.current_state, force_mqtt=force)

    def as_of_now(self) -> PlaybackSnapshot | None:
        """The known state, with the place in the song where it is by now."""
        state, since = self.current_state, self.current_state_at_monotonic
        if state is None or since is None or not state.is_playing or state.progress_ms is None:
            return state
        progress = state.progress_ms + int((time.monotonic() - since) * 1000)
        if state.duration_ms:
            progress = max(state.progress_ms, min(progress, state.duration_ms))
        return state.model_copy(update={"progress_ms": progress})

    def _as_shown(self) -> PlaybackSnapshot | None:
        """The known state, with the place in the song that somebody who counts on from the last message shows."""
        state = self.current_state
        if state is None or self._sent_progress is None:
            return state
        progress, since = self._sent_progress
        if progress is not None and state.is_playing:
            progress += int((time.monotonic() - since) * 1000)
        return state.model_copy(update={"progress_ms": progress})

    def line_is_old(self) -> None:
        """Somebody looks now: the next look asks for the queue and the heart as well."""
        if self._line is not None:
            self._line = self._line.model_copy(update={"queue_asked_at": None, "heart_asked_at": None})

    @property
    def command_is_running(self) -> bool:
        return self._commands_running > 0

    def _heart_of(self, state: PlaybackSnapshot) -> bool | None:
        held = self.hearts.held(state.item_id)
        if held is not None:
            return held
        known = self.current_state
        if state.item_saved is None and known is not None and state.item_id and known.item_id == state.item_id:
            return known.item_saved  # The question failed. That is no reason to forget the answer.
        return self.hearts.of(state.item_id) if state.item_saved is None else state.item_saved

    def run_in_background(self, work: Awaitable[None]) -> None:
        self._spawn(work)

    def songs_left_behind(self, songs: Collection[str]) -> None:
        self._songs_left_behind = (frozenset(songs), self._clock() + OLD_ANSWER_SECONDS)

    def _is_song_left_behind(self, state: PlaybackSnapshot | None) -> bool:
        songs, until = self._songs_left_behind
        return state is not None and state.item_id in songs and self._clock() < until

    def _without_old_values(self, state: PlaybackSnapshot) -> PlaybackSnapshot:
        now = self._clock()
        self._settled = {field: settled for field, settled in self._settled.items() if now < settled.until}
        update = {
            field: settled.new
            for field, settled in self._settled.items()
            if getattr(state, field) == settled.old and state.device_id == settled.device_id
        }
        volume = self.volume.shown(state)
        if volume != state.device_volume_percent:
            update["device_volume_percent"] = volume
        heart = self._heart_of(state)
        if heart is not state.item_saved:
            update["item_saved"] = heart
        return state.model_copy(update=update) if update else state

    def with_known_line(self, state: PlaybackSnapshot) -> PlaybackSnapshot | None:
        """The state with the queue and the heart of the last answer, when it is still the same song in the same order."""
        if self._line is None or self._line_key(state) != self._line_key(self._line):
            return None
        line, current = self._line, self.current_state
        same = current is not None and current.item_id == state.item_id
        saved = current.item_saved if same else self.hearts.of(state.item_id)
        return state.model_copy(update={field: getattr(line, field) for field in LINE_FIELDS} | {"item_saved": saved})

    @staticmethod
    def _line_key(state: PlaybackSnapshot) -> tuple[Any, ...]:
        return (state.item_id or state.item_uri, playback_context(state)["uri"], state.shuffle_state, state.smart_shuffle, state.repeat_state)

    async def publish_if_changed(self, new_state: PlaybackSnapshot | None, *, force: bool = False) -> bool:
        journal.changed("player", player_view(new_state))
        self.mark_spotify_success()
        self.mark_playback_check_succeeded()
        if new_state is not None:
            new_state = self._without_old_values(new_state)
            if new_state.queue_known:
                self._line = new_state
        if self._playback_observer is not None:
            try:
                self._playback_observer(new_state)
            except Exception:
                logger.exception("The playback observer failed")
        first_observation = not self._state_initialized
        track_changed = playback_track_changed(self.current_state, new_state)
        if new_state is not None:
            new_state = self._keep_known_line(new_state)
            if self._begins_again(new_state):
                self.context_starts.played(new_state)
            if starts_again(new_state):
                new_state = with_start(new_state, self.context_starts.songs(playback_context(new_state)["uri"]))
            self.editions.observe(new_state, track_preview_from_snapshot(new_state))
            self._look_up_edition(new_state.next_track)
            next_track = self.editions.resolve(new_state.next_track)
            upcoming = [self.editions.resolve(track) for track in new_state.upcoming]
            if next_track is not new_state.next_track or upcoming != new_state.upcoming:
                new_state = new_state.model_copy(update={"next_track": next_track, "upcoming": upcoming})
            self._history.observe(
                new_state,
                forward=self.forward_transition_expected,
                back=self.back_transition_expected,
                steps=self.expected_steps,
            )
            new_state = self._with_adjacent_tracks(new_state)
        changed = states_are_meaningfully_different(
            self._as_shown(),
            new_state,
            progress_drift_ms=self._settings.state_change_progress_drift_ms,
        ) or self._neighbour_hearts(new_state) != self._hearts_sent
        if not changed and not force and not first_observation:
            if self.current_state is not None and new_state is not None:
                self.current_state.queue_left = new_state.queue_left
                self.current_state.progress_ms = new_state.progress_ms
                self.current_state_at_monotonic = time.monotonic()
            return False

        self._state_initialized = True
        if track_changed:
            self.clear_forward_transition_expected()
            self.clear_back_transition_expected()
            self.expect_steps(())
        self.current_state = new_state
        self.current_state_at_monotonic = time.monotonic()
        self._version += 1
        self._load_older_tracks_once(new_state)
        await self.publish("playback.changed" if changed else "playback.refreshed", new_state, force_mqtt=force)
        return True

    def _begins_again(self, state: PlaybackSnapshot) -> bool:
        """The last song of a list has ended, or was skipped, and this is the first one again."""
        old = self.current_state
        if not starts_again(old) or old.queue_left != 0 or not playback_track_changed(old, state):
            return False
        if state.shuffle_state is not False or state.queue_left is not None or not state.queue_known or not state.next_track:
            return False
        if playback_context(state) != playback_context(old):
            return False
        if self.expected_steps:
            return self.expected_steps == ("next",)
        return self.forward_transition_expected or self._has_ended(old)

    def _has_ended(self, state: PlaybackSnapshot) -> bool:
        if not state.is_playing or state.progress_ms is None or self.current_state_at_monotonic is None:
            return False
        progress = state.progress_ms + int((time.monotonic() - self.current_state_at_monotonic) * 1000)
        return playback_ended(state.model_copy(update={"progress_ms": progress}), threshold_ms=TRACK_END_MS)

    def _keep_known_line(self, state: PlaybackSnapshot) -> PlaybackSnapshot:
        """Around a skip the queue can belong to another song than the state. That is no reason to forget."""
        known = self.current_state
        if state.queue_known or state.next_track or known is None or not known.next_track:
            return state
        if state.shuffle_state != known.shuffle_state or playback_context(state) != playback_context(known):
            return state
        line = [known.next_track, *known.upcoming]
        identity = state.item_id or state.item_uri
        if not identity:
            return state
        if identity != (known.item_id or known.item_uri):
            place = next((n for n, track in enumerate(line) if is_track(track, state)), None)
            if place is None:
                return state
            line = line[place + 1 :]
        return state.model_copy(update={"next_track": line[0], "upcoming": line[1:]}) if line else state

    def _with_adjacent_tracks(self, state: PlaybackSnapshot) -> PlaybackSnapshot:
        if not state.item_id and not state.item_uri:
            return state  # The history belongs to the song before this. What came before that one is not "previous" here.
        update: dict[str, Any] = {}
        # The song heard before is not "previous" when Spotify does not go back to it.
        previous = None if is_first(state) else self.editions.resolve(self._history.previous)
        if previous != state.previous_track:
            update["previous_track"] = previous
        following = state.next_track
        if following is None and self._settings.spotify_preload_next_enabled:
            following = self._history.following
        following = self.editions.resolve(following)
        if following != state.next_track:
            update["next_track"] = following
        # Only with what is known already. Each gets its own question when it is the next song.
        upcoming = [self.editions.resolve(track) for track in state.upcoming]
        if upcoming != state.upcoming:
            update["upcoming"] = upcoming
        return state.model_copy(update=update) if update else state

    def _load_older_tracks_once(self, state: PlaybackSnapshot | None) -> None:
        if self._older_tracks_loader is None or state is None:
            return
        add = self._history.wants_older()
        if add is None:
            return
        loader, self._older_tracks_loader = self._older_tracks_loader, None
        self._spawn(self._load_older_tracks(loader, state, add))

    async def _load_older_tracks(
        self,
        loader: Callable[[PlaybackSnapshot], Awaitable[list[dict[str, Any]]]],
        state: PlaybackSnapshot,
        add: Callable[[list[dict[str, Any]]], bool],
    ) -> None:
        try:
            tracks = await loader(state)
        except Exception as exc:
            # Nice to have. The login may not even allow it.
            logger.info("No earlier songs from Spotify: %s", type(exc).__name__)
            return
        if add(tracks):
            await self._publish_adjacent_tracks()

    def _look_up_edition(self, track: dict[str, Any] | None) -> None:
        """Ask once for each new next song which edition of it will play."""
        track_id = track.get("id") if track else None
        if self._edition_lookup is None or not track_id or track_id == self._edition_asked or is_episode(track):
            return
        if self.editions.knows(track_id) or not self._edition_lookup_allowed():
            return
        self._edition_asked = track_id
        self._spawn(self._learn_edition(self._edition_lookup, track_id))

    async def _learn_edition(
        self, lookup: Callable[[str], Awaitable[dict[str, Any] | None]], track_id: str
    ) -> None:
        try:
            plays = await lookup(track_id)
        except Exception as exc:
            # Nice to have. Without an answer the song stays as the queue names it.
            logger.info("The playable edition of the next song is unknown: %s", type(exc).__name__)
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403:
                self._edition_lookup = None  # Spotify does not offer it to this app.
            return
        # What played meanwhile is worth more than the answer.
        if plays is not None and not self.editions.knows(track_id):
            self.editions.learn(track_id, plays)
            await self._publish_adjacent_tracks()

    async def _publish_adjacent_tracks(self) -> None:
        if self.current_state is None:
            return
        completed = self._with_adjacent_tracks(self.current_state)
        if completed is not self.current_state:
            self.current_state = completed
            self._version += 1
            await self.publish("playback.changed", self.as_of_now())

    def mark_forward_transition_expected(self, ttl_seconds: float = 12.0) -> None:
        self._forward_transition_expected_until = time.monotonic() + ttl_seconds
        self._back_transition_expected_until = 0.0

    def expect_steps(self, steps: Sequence[str], ttl_seconds: float = 12.0) -> None:
        """The next other song is where these skips lead."""
        self._skip_steps = tuple(steps)
        self._skip_steps_until = time.monotonic() + ttl_seconds

    @property
    def expected_steps(self) -> tuple[str, ...]:
        return self._skip_steps if time.monotonic() < self._skip_steps_until else ()

    def mark_back_transition_expected(self, ttl_seconds: float = 12.0) -> None:
        self._back_transition_expected_until = time.monotonic() + ttl_seconds
        self._forward_transition_expected_until = 0.0

    @property
    def back_transition_expected(self) -> bool:
        return time.monotonic() < self._back_transition_expected_until

    def clear_back_transition_expected(self) -> None:
        self._back_transition_expected_until = 0.0

    def clear_forward_transition_expected(self) -> None:
        self._forward_transition_expected_until = 0.0

    @property
    def forward_transition_expected(self) -> bool:
        if self._forward_transition_expected_until <= 0:
            return False
        if time.monotonic() > self._forward_transition_expected_until:
            self.clear_forward_transition_expected()
            return False
        return True

    async def publish_metadata_changed(self) -> None:
        self._version += 1
        await self.publish("metadata.changed", self.as_of_now())

    def mark_spotify_success(self) -> None:
        self.last_poll_at = datetime.now(UTC).isoformat()
        self.last_spotify_error = None

    def mark_spotify_error(self, exc: Exception) -> None:
        self.last_poll_at = datetime.now(UTC).isoformat()
        journal.record("look_failed", problem=True, error=str(exc), type=type(exc).__name__)
        self.last_spotify_error = str(exc)
        code = error_code_for_exception(exc)
        # Here a parsing problem means an unusable Spotify answer, not a bad client payload.
        self.last_error_code = FAILED if code == INVALID_PAYLOAD else code

    def mark_playback_check_succeeded(self) -> None:
        self.last_playback_check_at_ms = int(time.time() * 1000)
        self.last_playback_check_monotonic = time.monotonic()
        self.playback_check_ok = True

    def mark_playback_check_failed(self) -> None:
        self.playback_check_ok = False

    async def publish(self, event: str, state: PlaybackSnapshot | None, *, force_mqtt: bool = False) -> None:
        self._hearts_sent = self._neighbour_hearts(state)
        self._sent_progress = (state.progress_ms if state is not None else None, time.monotonic())
        envelope = StateEnvelope(event=event, state=state, version=self._version)
        payload = envelope.model_dump(mode="json")
        text = json.dumps(payload)

        async with self._lock:
            websockets = list(self._websockets)

        stale: list[WebSocket] = []
        for websocket in websockets:
            try:
                await websocket.send_text(text)
            except RuntimeError:
                stale.append(websocket)

        if stale:
            async with self._lock:
                for websocket in stale:
                    self._websockets.discard(websocket)

        if self._mqtt_client is not None:
            topic = f"{self._settings.mqtt_topic_prefix}/playback"
            self._publish_mqtt_json(topic, payload, retain=True, force=force_mqtt)
            if self._mqtt_snapshot_factory is not None:
                snapshot = await self._mqtt_snapshot_factory(self._version, state, force_mqtt)
                self._publish_mqtt_json(
                    self.mqtt_topic("state"),
                    retain=True,
                    payload=snapshot,
                    force=force_mqtt,
                )

    async def publish_mqtt_config(self) -> None:
        if self._mqtt_client is None or self._mqtt_config_factory is None:
            return
        self._publish_mqtt_json(self.mqtt_topic("config"), self._mqtt_config_factory(), retain=True)

    def mqtt_topic(self, leaf: str) -> str:
        prefix = self._settings.mqtt_knob_topic_prefix.strip("/")
        device_id = self._settings.mqtt_knob_device_id.strip("/")
        return f"{prefix}/{device_id}/{leaf}"

    def mqtt_topic_key(self, topic: str) -> str:
        prefix = self.mqtt_topic("")
        if topic.startswith(prefix):
            return topic[len(prefix) :]
        return topic

    def mqtt_topics(self) -> dict[str, str]:
        return {
            "legacy_playback": f"{self._settings.mqtt_topic_prefix}/playback",
            "state": self.mqtt_topic("state"),
            "control_state": self.mqtt_topic("control_state"),
            "config": self.mqtt_topic("config"),
            "command": self.mqtt_topic("command"),
            "command_result": self.mqtt_topic("command_result"),
            "availability": self.mqtt_topic("availability"),
            "library_root": self.mqtt_topic("library/root"),
            "library_page": self.mqtt_topic("library/page"),
            "library_playlists": self.mqtt_topic("library/playlists"),
            "devices": self.mqtt_topic("devices"),
            "status": self.mqtt_topic("status"),
            "request": self.mqtt_topic("request"),
            "request_result": self.mqtt_topic("request_result"),
            "art_current": self.mqtt_topic("art/current/rgb565"),
            "art_next": self.mqtt_topic("art/next/rgb565"),
            "art_previous": self.mqtt_topic("art/previous/rgb565"),
        }

    def _on_mqtt_connect(self, client, _, __, reason_code, ___) -> None:
        journal.record("mqtt", problem=reason_code != 0, link="up" if reason_code == 0 else "refused", reason=str(reason_code))
        if reason_code != 0:
            self.mqtt_connected = False
            self.last_mqtt_disconnect_reason = f"connect_failed:{reason_code}"
            self.last_spotify_error = f"MQTT connect failed: {reason_code}"
            return
        self.mqtt_connected = True
        self.last_mqtt_connect_at = datetime.now(UTC).isoformat()
        self.last_mqtt_disconnect_reason = None
        client.subscribe(self.mqtt_topic("command"), qos=self._settings.mqtt_qos)
        client.subscribe(self.mqtt_topic("request"), qos=self._settings.mqtt_qos)
        client.subscribe(self.mqtt_topic("availability"), qos=self._settings.mqtt_qos)
        for topic in self._mqtt_topic_handlers:
            client.subscribe(topic, qos=self._settings.mqtt_qos)
        if self._mqtt_loop is not None:
            self._mqtt_loop.call_soon_threadsafe(self._schedule_connect_hooks)

    def _schedule_connect_hooks(self) -> None:
        if self._was_connected:
            self._spawn(self.send_retained_again())
        self._was_connected = True
        for hook in self._mqtt_connect_hooks:
            self._spawn(hook())

    async def send_retained_again(self) -> None:
        """After a reconnect. The server may have restarted without what it had, or missed a message meanwhile."""
        if self._mqtt_client is None:
            return
        for topic, payload in list(self._mqtt_retained.items()):
            self._mqtt_client.publish(topic, payload, qos=self._settings.mqtt_qos, retain=True)
        if self._state_initialized:
            # Once more, with the place in the song where it is by now.
            await self.publish("playback.refreshed", self.as_of_now(), force_mqtt=True)

    def _spawn(self, coroutine: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _on_mqtt_disconnect(self, _client, _userdata, _disconnect_flags, reason_code, _properties) -> None:
        journal.record("mqtt", problem=True, link="down", reason=str(reason_code))
        self.mqtt_connected = False
        self.last_mqtt_disconnect_at = datetime.now(UTC).isoformat()
        self.last_mqtt_disconnect_monotonic = time.monotonic()
        self.last_mqtt_disconnect_reason = str(reason_code)

    def _on_mqtt_message(self, _, __, message) -> None:
        if self._mqtt_loop is None:
            return
        # An exception here would end the MQTT network thread, so never fail on odd bytes.
        payload = bytes(message.payload).decode("utf-8", errors="replace")
        retained = bool(getattr(message, "retain", False))
        received_at = time.monotonic()
        self._mqtt_loop.call_soon_threadsafe(
            lambda: self._spawn(
                self._handle_mqtt_message(message.topic, payload, retained=retained, received_at=received_at)
            )
        )

    async def _handle_mqtt_message(
        self,
        topic: str,
        payload: str,
        *,
        retained: bool = False,
        received_at: float | None = None,
    ) -> None:
        extra_handler = self._mqtt_topic_handlers.get(topic)
        if extra_handler is not None:
            await extra_handler(payload, retained)
            return
        previous_display = self.knob_display_state()
        if topic == self.mqtt_topic("availability"):
            try:
                availability = json.loads(payload)
                self.last_mqtt_availability = availability if isinstance(availability, dict) else {"value": availability}
            except json.JSONDecodeError:
                self.last_mqtt_availability = {"value": payload}
            journal.changed("knob", knob_view(self.last_mqtt_availability))
            self.last_mqtt_availability_at = datetime.now(UTC).isoformat()
            self._knob_used_since_availability = False
            self.mark_mqtt_activity(source="availability", payload=self.last_mqtt_availability)
            self._report_display_change(previous_display)
            return
        if topic == self.mqtt_topic("request"):
            journal.record("asked", message=readable(payload))
            summary = mqtt_activity_payload_summary(payload)
            self.mark_mqtt_activity(source="request", payload=summary)
            if not is_background_request(summary):
                self._knob_used_since_availability = True
            self._report_display_change(previous_display)
            await self._handle_mqtt_rpc(payload, self._mqtt_request_handler, self.mqtt_topic("request_result"), "request")
            return
        if topic != self.mqtt_topic("command"):
            return

        received_at = time.monotonic() if received_at is None else received_at
        summary = mqtt_activity_payload_summary(payload)
        about.set(summary.get("request_id"))  # Each message has a task, and so a context, of its own.
        journal.record("pressed", message=readable(payload), knob_shows=self._version)
        self.mark_mqtt_activity(source="command", payload=summary)
        self._knob_used_since_availability = True
        self._report_display_change(previous_display)
        self._mqtt_command_generation += 1
        generation = self._mqtt_command_generation
        is_volume_command = mqtt_payload_type(payload) == "volume_set"
        if is_volume_command:
            self._latest_volume_generation = generation

        reply = _CommandReply()
        clock = CommandClock(summary.get("type"), received_at)
        early_answer = self._understands_early_answer(payload)

        async def run() -> None:
            _command_reply.set(reply)
            volume = volume_of(payload) if is_volume_command else None
            async with self._command_turn(summary.get("type"), summary.get("request_id"), clock, volume):
                handler = self._mqtt_command_handler
                if is_volume_command and generation != self._latest_volume_generation:
                    handler = superseded_volume_handler
                elif is_bare_switch(payload) and self.newer_switch_waits():
                    handler = superseded_switch_handler
                await self._handle_mqtt_rpc(
                    payload, handler, self.mqtt_topic("command_result"), "command", reply=reply
                )

        # A task in both cases. Otherwise one that needs no task could overtake one that came before it.
        work = asyncio.ensure_future(run())
        if not early_answer:
            await work
            return
        reply.tell_accepted = lambda: self._publish_unconfirmed_result(payload, reply, received_at)
        remaining = received_at + COMMAND_RESULT_DEADLINE_SECONDS - time.monotonic()
        done, _ = await asyncio.wait({work}, timeout=max(0.0, remaining))
        if not done and not reply.sent:
            # The knob is about to give up. The command goes on. The retained state shows its success, and a
            # late result its failure.
            reply.sent = True
            clock.note("answered")
            await self._publish_unconfirmed_result(payload, reply, received_at)
        await work

    def _understands_early_answer(self, payload: str) -> bool:
        """Older firmware shows an unconfirmed answer as an error, so it gets only the final one."""
        if isinstance(self.last_mqtt_availability, dict) and "display" in self.last_mqtt_availability:
            return True
        try:
            command = json.loads(payload)
        except json.JSONDecodeError:
            return False
        return isinstance(command, dict) and (command.get("transfer") is True or command.get("type") == "play_last")

    async def _publish_unconfirmed_result(self, payload: str, reply: "_CommandReply", received_at: float) -> None:
        summary = mqtt_activity_payload_summary(payload)
        await self._publish_mqtt_rpc_response(
            self.mqtt_topic("command_result"),
            {
                "ok": True,
                "request_id": summary.get("request_id"),
                "command": summary.get("type"),
                "phase": "accepted" if reply.accepted else "pending",
                "state_confirmed": False,
                "confirmation_reason": "deadline_reached",
                "state_version": self.version,
                "latency_ms": round((time.monotonic() - received_at) * 1000, 3),
            },
        )

    def mark_mqtt_command_accepted(self) -> None:
        """Spotify took this command; only the confirmation is still missing."""
        reply = _command_reply.get()
        if reply is not None:
            reply.accepted = True

    async def tell_command_accepted(self) -> None:
        """Answer the running command now, if the knob understands that the confirmation is still missing."""
        reply = _command_reply.get()
        if reply is not None and reply.tell_accepted is not None and not reply.sent:
            reply.sent = True
            note_command_step("answered")
            await reply.tell_accepted()

    @asynccontextmanager
    async def _command_turn(
        self, command_type: str | None, request_id: str | None, clock: CommandClock | None = None, volume: int | None = None
    ) -> AsyncIterator[None]:
        """One command at a time, in the order in which they came."""
        command = _WaitingCommand(command_type, request_id, volume=volume)
        self._waiting_commands.append(command)
        self._command_arrived.set()
        try:
            await self._mqtt_command_lock.acquire()
        finally:
            self._waiting_commands.remove(command)
        self._running_command = command
        about_token = about.set(request_id or about.get())
        clock = clock or CommandClock(command_type, command.arrived_at)
        clock.note("turn")
        clock_token = running_command.set(clock)
        try:
            with self.command_runs():
                yield
        finally:
            self._running_command = None
            running_command.reset(clock_token)
            journal.record("timing", command=clock.type, **{f"{step}_ms": round(ms) for step, ms in clock.steps.items()})
            about.reset(about_token)
            if clock.steps.keys() & {"sent", "answered"}:
                command_times.add(clock)
            self._mqtt_command_lock.release()

    @property
    def command_waits(self) -> bool:
        return bool(self._waiting_commands)

    def newer_volume_waits(self) -> bool:
        """Then nobody needs to know any more what became of the running one."""
        running = self._running_command
        return any(
            command.type == "volume_set" and (running is None or command.request_id != running.request_id)
            for command in self._waiting_commands
        )

    def volume_in_line(self) -> _WaitingCommand | None:
        """The last volume, when nothing but volumes waits. It is not sent ahead of anything it could belong to."""
        if not self._waiting_commands or any(command.type != "volume_set" for command in self._waiting_commands):
            return None
        last = self._waiting_commands[-1]
        return last if last.volume is not None and not last.sent_ahead else None

    def volume_was_sent_ahead(self) -> bool:
        return self._running_command is not None and self._running_command.sent_ahead

    async def wait_for_command(self) -> None:
        self._command_arrived.clear()
        await self._command_arrived.wait()

    def newer_switch_waits(self) -> bool:
        """A later "play" or "pause" is in line. Whatever the running one does, that one decides."""
        running = self._running_command
        return any(
            command.type in SWITCHES and (running is None or command.request_id != running.request_id)
            for command in self._waiting_commands
        )

    def skip_waits(self) -> bool:
        """Whether the command after the running one is another skip, and not only the same one sent again."""
        if not self._waiting_commands:
            return False
        following = self._waiting_commands[0]
        if following.type not in SKIP_COMMANDS:
            return False
        if following.request_id is None:
            return True
        running = self._running_command
        known = following.request_id in self._mqtt_rpc_cache("command")
        return not known and (running is None or running.request_id != following.request_id)

    async def wait_for_skip(self) -> None:
        while not self.skip_waits():
            self._command_arrived.clear()
            await self._command_arrived.wait()

    def hold_state(self) -> None:
        """From a skip until its check has ended, the regular polls would only show songs on the way."""
        self._state_held_until = time.monotonic() + STATE_HELD_LIMIT_SECONDS

    def release_state(self) -> None:
        self._state_held_until = 0.0

    @property
    def state_held(self) -> bool:
        return time.monotonic() < self._state_held_until

    def _report_display_change(self, previous_display: str) -> None:
        if (
            self._display_active_handler is not None
            and previous_display != "active"
            and self.knob_display_state() == "active"
        ):
            self._display_active_handler()

    async def execute_command(self, command: dict[str, Any], *, result_topic: str) -> None:
        """Run a command from another MQTT source through the knob's command path.

        It waits for the same lock and gets the same guards and confirmation, but it does not count
        as knob activity and the answer goes to its own topic.
        """
        async with self._command_turn(command.get("type"), command.get("request_id")):
            await self._handle_mqtt_rpc(json.dumps(command), self._mqtt_command_handler, result_topic, "command")

    async def _handle_mqtt_rpc(
        self,
        payload: str,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None,
        result_topic: str,
        label: str,
        *,
        reply: "_CommandReply | None" = None,
    ) -> None:
        if reply is None:
            reply = _CommandReply()
        if handler is None:
            return
        message: dict[str, Any] | None = None
        received_at = datetime.now(UTC)
        try:
            message = json.loads(payload)
            if not isinstance(message, dict):
                raise ValueError(f"MQTT {label} payload must be a JSON object.")
            if label == "command":
                self.mark_mqtt_command_received(message)
            cached = self.cached_mqtt_rpc_result(label, message.get("request_id"))
            if cached is not None:
                response = cached
                await self._publish_rpc_result(result_topic, response, reply)
                if label == "command":
                    self.mark_mqtt_command_result(response)
                self.mark_mqtt_rpc_history(label=label, payload=message, response=response)
                return
            if label == "command":
                self.mark_mqtt_command_pending(message)
            result = await handler(message)
            response = {
                "ok": True,
                "request_id": message.get("request_id"),
                label: message.get("type"),
            }
            if isinstance(result, dict):
                response.update(result)
            else:
                response["result"] = result
            if label == "command" and response.get("state_confirmed") is True:
                note_command_step("confirmed")
            if response.get("ok") is False and not isinstance(response.get("error_envelope"), dict):
                response["error_envelope"] = error_envelope(
                    FAILED,
                    str(response.get("error") or response.get("reason") or "command failed"),
                    error_type="CommandNotConfirmed",
                    source=f"mqtt_{label}",
                )
        except Exception as exc:
            journal.failure("failed", exc, message=message)
            response = {"ok": False, "error": str(exc), "error_envelope": exception_envelope(exc, source=f"mqtt_{label}")}
            if message is not None:
                response["request_id"] = message.get("request_id")
                response[label] = message.get("type")
        finally:
            if label == "command" and message is not None:
                self.clear_mqtt_command_pending()

        completed_at = datetime.now(UTC)
        response["received_at"] = received_at.isoformat()
        response["completed_at"] = completed_at.isoformat()
        response["latency_ms"] = round((completed_at - received_at).total_seconds() * 1000, 3)
        self.remember_mqtt_rpc_result(label, response)
        if isinstance(response.get("error_envelope"), dict):
            self.last_error_code = response["error_envelope"].get("code") or self.last_error_code
        if label == "command":
            self.mark_mqtt_command_result(response)
        self.mark_mqtt_rpc_history(label=label, payload=message, response=response)

        await self._publish_rpc_result(result_topic, response, reply)

    async def _publish_rpc_result(self, result_topic: str, response: dict[str, Any], reply: "_CommandReply") -> None:
        """After an early answer only a failure is worth a second message; the state shows a success.

        And a skip that ended on the song where it began: there the state shows nothing new, and the knob
        would go on waiting for another song.

        Firmware that knows nothing of late results drops them, because it has no open command with that
        id any more. Without an id it would take the result for another command, so that is not sent.
        """
        if reply.sent:
            failed = response.get("ok") is False or response.get("state_confirmed") is False
            same_song = response.get("confirmation_reason") == "track_restarted"
            if not (failed or same_song) or not response.get("request_id"):
                return
            if failed:
                response = response | {"late": True}
        elif not response.get("idempotent_replay"):
            note_command_step("answered")
        await self._publish_mqtt_rpc_response(result_topic, response)

    async def _publish_mqtt_rpc_response(self, result_topic: str, response: dict[str, Any]) -> None:
        if self._mqtt_client is not None:
            text = json.dumps(response)
            self._mqtt_client.publish(
                result_topic,
                text,
                qos=self._settings.mqtt_qos,
                retain=False,
            )
            telemetry.record_mqtt_publish(
                topic=result_topic,
                payload_kind="json",
                payload_bytes=len(text.encode()),
                retain=False,
                qos=self._settings.mqtt_qos,
                published=True,
                detail=text,
            )

    async def publish_mqtt_retained(self, topic_key: str, payload: dict[str, Any], *, force: bool = False) -> None:
        if self._mqtt_client is None:
            return
        self._publish_mqtt_json(self.mqtt_topic(topic_key), payload, retain=True, force=force)

    async def publish_mqtt_retained_bytes(self, topic_key: str, payload: bytes) -> None:
        if self._mqtt_client is None:
            return
        self._publish_mqtt_bytes(self.mqtt_topic(topic_key), payload, retain=True)

    def publish_mqtt_text(self, topic: str, payload: str, *, retain: bool, qos: int | None = None) -> None:
        """Publish a small payload without retained deduplication; an empty retained one clears a topic."""
        if self._mqtt_client is None:
            return
        qos = self._settings.mqtt_qos if qos is None else qos
        self._mqtt_client.publish(topic, payload, qos=qos, retain=retain)
        if retain:
            self._mqtt_payload_fingerprints.pop(topic, None)
        telemetry.record_mqtt_publish(
            topic=topic,
            payload_kind="text",
            payload_bytes=len(payload.encode()),
            retain=retain,
            qos=qos,
            published=True,
            detail=payload,
        )

    def _publish_mqtt_json(self, topic: str, payload: dict[str, Any], *, retain: bool, force: bool = False) -> bool:
        if self._mqtt_client is None:
            return False

        text = json.dumps(payload)
        payload_bytes = len(text.encode())
        if retain:
            self._mqtt_retained[topic] = text
            fingerprint = mqtt_payload_fingerprint(payload)
            if not force and self._mqtt_payload_fingerprints.get(topic) == fingerprint:
                self._remember_retained_payload(
                    topic=topic,
                    payload_kind="json",
                    payload_bytes=payload_bytes,
                    fingerprint=fingerprint,
                    published=False,
                    detail=text,
                )
                telemetry.record_mqtt_publish(
                    topic=topic,
                    payload_kind="json",
                    payload_bytes=payload_bytes,
                    retain=retain,
                    qos=self._settings.mqtt_qos,
                    published=False,
                    skipped_reason="duplicate_retained_payload",
                    detail=text,
                )
                return False
            self._mqtt_payload_fingerprints[topic] = fingerprint
            self._remember_retained_payload(
                topic=topic,
                payload_kind="json",
                payload_bytes=payload_bytes,
                fingerprint=fingerprint,
                published=True,
                detail=text,
            )

        self._mqtt_client.publish(topic, text, qos=self._settings.mqtt_qos, retain=retain)
        telemetry.record_mqtt_publish(
            topic=topic,
            payload_kind="json",
            payload_bytes=payload_bytes,
            retain=retain,
            qos=self._settings.mqtt_qos,
            published=True,
            detail=text,
        )
        return True

    def _publish_mqtt_bytes(self, topic: str, payload: bytes, *, retain: bool) -> bool:
        if self._mqtt_client is None:
            return False

        if retain:
            self._mqtt_retained[topic] = payload
            fingerprint = f"bytes:{hashlib.sha256(payload).hexdigest()}"
            detail = f"<{len(payload)} binary bytes sha256={hashlib.sha256(payload).hexdigest()}>"
            if self._mqtt_payload_fingerprints.get(topic) == fingerprint:
                self._remember_retained_payload(
                    topic=topic,
                    payload_kind="bytes",
                    payload_bytes=len(payload),
                    fingerprint=fingerprint,
                    published=False,
                    detail=detail,
                )
                telemetry.record_mqtt_publish(
                    topic=topic,
                    payload_kind="bytes",
                    payload_bytes=len(payload),
                    retain=retain,
                    qos=self._settings.mqtt_qos,
                    published=False,
                    skipped_reason="duplicate_retained_payload",
                    detail=detail,
                )
                return False
            self._mqtt_payload_fingerprints[topic] = fingerprint
            self._remember_retained_payload(
                topic=topic,
                payload_kind="bytes",
                payload_bytes=len(payload),
                fingerprint=fingerprint,
                published=True,
                detail=detail,
            )

        self._mqtt_client.publish(topic, payload, qos=self._settings.mqtt_qos, retain=retain)
        telemetry.record_mqtt_publish(
            topic=topic,
            payload_kind="bytes",
            payload_bytes=len(payload),
            retain=retain,
            qos=self._settings.mqtt_qos,
            published=True,
            detail=f"<{len(payload)} binary bytes sha256={hashlib.sha256(payload).hexdigest()}>",
        )
        return True

    def _remember_retained_payload(
        self,
        *,
        topic: str,
        payload_kind: str,
        payload_bytes: int,
        fingerprint: str,
        published: bool,
        detail: str,
    ) -> None:
        preview = detail if len(detail) <= 600 else detail[:600] + "..."
        self._mqtt_retained_payloads[topic] = {
            "topic": topic,
            "topic_key": self.mqtt_topic_key(topic),
            "payload_kind": payload_kind,
            "payload_bytes": payload_bytes,
            "fingerprint": fingerprint,
            "published": published,
            "updated_at": datetime.now(UTC).isoformat(),
            "preview": preview,
        }
        self._mqtt_retained_payloads.move_to_end(topic, last=False)
        while len(self._mqtt_retained_payloads) > 64:
            self._mqtt_retained_payloads.popitem(last=True)


def mqtt_payload_fingerprint(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("payload_hash"), str):
        normalized = strip_mqtt_volatile_fields(payload)
        encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        return f"state:{hashlib.sha256(encoded).hexdigest()}"
    if isinstance(payload.get("hash"), str):
        return f"hash:{payload['hash']}"

    normalized = strip_mqtt_volatile_fields(payload)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def mqtt_payload_type(payload: str) -> str | None:
    try:
        message = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(message, dict):
        return None
    message_type = message.get("type")
    return message_type if isinstance(message_type, str) else None


def is_bare_switch(payload: str) -> bool:
    """A "play" or "pause" that says nothing else, such as what to play or where."""
    message = readable(payload)
    return isinstance(message, dict) and message.get("type") in SWITCHES and not message.keys() - {"type", "request_id"}


async def superseded_switch_handler(_: dict[str, Any]) -> dict[str, Any]:
    return await superseded_volume_handler(_) | {"reason": "superseded_by_newer_switch"}


def volume_of(payload: str) -> int | None:
    """A volume that is certain to be a good one. Anything else is left to the command itself, which says what is wrong."""
    try:
        value = json.loads(payload).get("volume_percent")
    except (ValueError, AttributeError):
        return None
    return value if type(value) is int and 0 <= value <= 100 else None


async def superseded_volume_handler(_: dict[str, Any]) -> dict[str, Any]:
    return {
        "ignored": True,
        "reason": "superseded_by_newer_volume",
        "phase": "confirmed",
        "state_confirmed": True,
        "state_refresh_ok": None,
        "state_publish_forced": False,
        "playback_affecting": False,
    }


def strip_mqtt_volatile_fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: strip_mqtt_volatile_fields(item)
            for key, item in value.items()
            if key not in {"updated_at_ms", "version", "progress_ms", "payload_hash", "playback_hash"}
        }
    if isinstance(value, list):
        return [strip_mqtt_volatile_fields(item) for item in value]
    return value


class ActivityAwarePoller:
    """Waits between polls and reacts when the reason for the wait changes.

    A wait gets shorter when a consumer returns, when the knob display turns on, or when playback
    starts. It never gets longer once started. Shortening respects the Spotify rate limit backoff.
    """

    _interval_seconds: float
    _interval_strategy: Callable[[float], float] | None
    _idle_interval_seconds: float | None
    _active_strategy: Callable[[], bool] | None
    _display_strategy: Callable[[], str] | None
    _quiet_max_interval_seconds: float | None
    _activity_check_seconds: float

    def _init_waiting(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()
        self._wake: asyncio.Event | None = None
        self._wake_requested = False
        self._next_poll_at: float | None = None
        self._last_poll_started_at: float | None = None
        self._quiet_polls = 0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stopped.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    @property
    def alive(self) -> bool:
        return self._task is not None and not self._task.done()

    def next_check_in_seconds(self) -> float:
        """Seconds until the next planned poll; zero or less when it is due or running."""
        if self._next_poll_at is None:
            return 0.0
        return self._next_poll_at - time.monotonic()

    def request_immediate_check(self) -> None:
        self._wake_requested = True
        if self._wake is not None:
            self._wake.set()

    async def _run(self) -> None:
        raise NotImplementedError

    def _is_quiet(self) -> bool:
        """True when nobody is looking and nothing is expected to change."""
        return False

    def _note_poll_finished(self) -> None:
        self._quiet_polls = self._quiet_polls + 1 if self._is_quiet() else 0

    def _consumers_active(self) -> bool:
        return self._active_strategy is None or self._active_strategy()

    def _display(self) -> str:
        return "active" if self._display_strategy is None else self._display_strategy()

    def _base_interval_seconds(self) -> float:
        interval = self._interval_seconds
        if self._idle_interval_seconds is not None and not self._consumers_active():
            return max(interval, self._idle_interval_seconds)
        if self._quiet_max_interval_seconds is not None and self._is_quiet():
            stepped = interval * 2 ** min(self._quiet_polls, 16)
            return max(interval, min(stepped, self._quiet_max_interval_seconds))
        return interval

    def current_interval_seconds(self) -> float:
        """The wait that fits the present situation, before any rate limit backoff."""
        return self._base_interval_seconds()

    def _next_interval_seconds(self) -> float:
        interval = self._base_interval_seconds()
        if self._interval_strategy is None:
            return interval
        return max(interval, self._interval_strategy(interval))

    def _wait_anchor(self, started_at: float) -> float:
        return started_at

    def _allowed_from(self, resume_at: float, interval: float, now: float) -> float:
        """Push a shortened wait back when the rate limiter currently asks for a slower pace."""
        if self._interval_strategy is None:
            return resume_at
        backoff = self._interval_strategy(interval)
        return max(resume_at, now + backoff) if backoff > interval else resume_at

    def _on_wait_started(self) -> None:
        pass

    async def _wait_for_next_poll(self) -> None:
        if self._wake is None:
            self._wake = asyncio.Event()
        started_at = time.monotonic()
        interval = self._base_interval_seconds()
        self._next_poll_at = started_at + self._next_interval_seconds()
        self._on_wait_started()
        while (remaining := self._next_poll_at - time.monotonic()) > 0:
            self._wake.clear()
            if not self._wake_requested:
                try:
                    await asyncio.wait_for(self._wake.wait(), min(remaining, self._activity_check_seconds))
                except TimeoutError:
                    pass
            now = time.monotonic()
            if self._wake_requested:
                self._wake_requested = False
                # Leave a short gap, so a flickering display cannot turn into a request storm.
                last_poll = self._last_poll_started_at or started_at
                resume_at = last_poll + min(1.0, self._interval_seconds)
                self._next_poll_at = min(
                    self._next_poll_at, self._allowed_from(resume_at, self._interval_seconds, now)
                )
            current = self._base_interval_seconds()
            if current < interval:
                interval = current
                resume_at = self._wait_anchor(started_at) + current
                self._next_poll_at = min(self._next_poll_at, self._allowed_from(resume_at, current, now))


class StatePoller(ActivityAwarePoller):
    def __init__(
        self,
        fetch_state: Callable[[], Awaitable[PlaybackSnapshot | None]],
        broker: ConnectionBroker,
        interval_seconds: float,
        interval_strategy: Callable[[float], float] | None = None,
        idle_interval_seconds: float | None = None,
        active_strategy: Callable[[], bool] | None = None,
        track_end_refresh_padding_seconds: float = 0.0,
        activity_check_seconds: float = 1.0,
        display_strategy: Callable[[], str] | None = None,
        quiet_max_interval_seconds: float | None = None,
        display_off_interval_seconds: float | None = None,
        on_poll_settled: Callable[[], None] | None = None,
    ) -> None:
        self._fetch_state = fetch_state
        self._broker = broker
        self._interval_seconds = interval_seconds
        self._interval_strategy = interval_strategy
        self._idle_interval_seconds = idle_interval_seconds
        self._active_strategy = active_strategy
        self._activity_check_seconds = activity_check_seconds
        self._track_end_refresh_padding_seconds = track_end_refresh_padding_seconds
        self._display_strategy = display_strategy
        self._quiet_max_interval_seconds = quiet_max_interval_seconds
        self._display_off_interval_seconds = display_off_interval_seconds
        self._on_poll_settled = on_poll_settled
        self._init_waiting()

    async def poll_once(self) -> bool:
        return await self._broker.look(self._fetch_state)

    async def _run(self) -> None:
        while not self._stopped.is_set():
            self._last_poll_started_at = time.monotonic()
            try:
                await self.poll_once()
            except Exception as exc:
                # Keep the local bridge alive if Spotify is briefly unavailable.
                self._broker.mark_spotify_error(exc)
                self._broker.mark_playback_check_failed()
            self._note_poll_finished()
            await self._wait_for_next_poll()

    def _on_wait_started(self) -> None:
        if self._on_poll_settled is not None:
            self._on_poll_settled()

    def _wait_anchor(self, started_at: float) -> float:
        # A command may have refreshed the state during the wait; count from that newer check.
        return max(started_at, self._broker.last_playback_check_monotonic or started_at)

    def _is_playing(self) -> bool:
        return bool(self._broker.current_state and self._broker.current_state.is_playing)

    def _is_quiet(self) -> bool:
        return not self._is_playing() and self._display() != "active"

    def _base_interval_seconds(self) -> float:
        interval = super()._base_interval_seconds()
        if self._idle_interval_seconds is not None and not self._consumers_active():
            return interval
        if self._display_off_interval_seconds is not None and self._is_playing() and self._display() == "off":
            interval = max(interval, self._display_off_interval_seconds)
        return min(interval, self._track_end_interval_seconds() or interval)

    def _track_end_interval_seconds(self) -> float | None:
        state = self._broker.current_state
        if (
            state is None
            or not state.is_playing
            or state.progress_ms is None
            or state.duration_ms is None
            or state.duration_ms <= 0
        ):
            return None
        remaining_ms = state.duration_ms - state.progress_ms
        if remaining_ms <= 0:
            return 1.0
        return max(1.0, (remaining_ms / 1000) + self._track_end_refresh_padding_seconds)


class PeriodicPoller(ActivityAwarePoller):
    def __init__(
        self,
        task: Callable[[], Awaitable[None]],
        interval_seconds: float,
        *,
        error_handler: Callable[[Exception], None] | None = None,
        interval_strategy: Callable[[float], float] | None = None,
        idle_interval_seconds: float | None = None,
        active_strategy: Callable[[], bool] | None = None,
        activity_check_seconds: float = 1.0,
        display_strategy: Callable[[], str] | None = None,
        quiet_max_interval_seconds: float | None = None,
    ) -> None:
        self._task_callback = task
        self._interval_seconds = interval_seconds
        self._error_handler = error_handler
        self._interval_strategy = interval_strategy
        self._idle_interval_seconds = idle_interval_seconds
        self._active_strategy = active_strategy
        self._activity_check_seconds = activity_check_seconds
        self._display_strategy = display_strategy
        self._quiet_max_interval_seconds = quiet_max_interval_seconds
        self._init_waiting()

    async def poll_once(self) -> None:
        await self._task_callback()

    async def _run(self) -> None:
        while not self._stopped.is_set():
            self._last_poll_started_at = time.monotonic()
            try:
                await self.poll_once()
            except Exception as exc:
                if self._error_handler is not None:
                    self._error_handler(exc)
            self._note_poll_finished()
            await self._wait_for_next_poll()

    def _is_quiet(self) -> bool:
        return self._display() != "active"
