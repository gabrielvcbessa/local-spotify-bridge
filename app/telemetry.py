from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import json
from math import ceil
import re
from threading import Lock
from time import monotonic, time
from typing import Any

from .journal import journal, readable


DEFAULT_PERIODS_SECONDS: dict[str, int] = {
    "1h": 3600,
    "3h": 3 * 3600,
    "6h": 6 * 3600,
    "12h": 12 * 3600,
    "1d": 24 * 3600,
    "3d": 3 * 24 * 3600,
    "7d": 7 * 24 * 3600,
}


COUNTED_AS = {"ok": "ok", "published": "ok", "skipped": "skipped", "cancelled": "cancelled"}
COMMANDS_KEPT = 200  # Of each type.
# A song or a list in the path would give every one of them a row of its own.
ID_IN_PATH = re.compile(r"(?<=/)[0-9A-Za-z]{22}(?=/|$)")


@dataclass(frozen=True, slots=True)
class TelemetryEvent:
    ts: float
    kind: str
    request_type: str
    target: str
    status: str
    status_code: int | None = None
    latency_ms: float | None = None
    payload_bytes: int | None = None
    retain: bool | None = None
    qos: int | None = None
    wait_seconds: float | None = None
    retry_after: str | None = None
    error: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["at"] = datetime.fromtimestamp(self.ts, UTC).isoformat()
        return payload


class BridgeTelemetry:
    def __init__(self, *, max_events: int = 20_000, retention_seconds: float = 7 * 24 * 3600) -> None:
        self._events: deque[TelemetryEvent] = deque(maxlen=max_events)
        self._retention_seconds = retention_seconds
        self._lock = Lock()

    def configure(self, *, max_events: int, retention_seconds: float) -> None:
        with self._lock:
            existing = list(self._events)[-max_events:]
            self._events = deque(existing, maxlen=max_events)
            self._retention_seconds = retention_seconds
            self._prune_locked(time())

    def record_spotify_api(
        self,
        *,
        method: str,
        path: str,
        status_code: int | None,
        latency_ms: float | None,
        wait_seconds: float,
        retry_after: str | None,
        error: str | None = None,
        detail: str | None = None,
        cancelled: bool = False,
    ) -> None:
        status = "ok" if status_code is not None and 200 <= status_code < 400 and error is None else "error"
        if cancelled:
            status = "cancelled"
        self._append(
            TelemetryEvent(
                ts=time(),
                kind="spotify_api_request",
                request_type=f"{method.upper()} {ID_IN_PATH.sub('{id}', path)}",
                target=path,
                status=status,
                status_code=status_code,
                latency_ms=latency_ms,
                wait_seconds=wait_seconds,
                retry_after=retry_after,
                error=error,
                detail=truncate_detail(detail),
            )
        )

    def record_mqtt_publish(
        self,
        *,
        topic: str,
        payload_kind: str,
        payload_bytes: int,
        retain: bool,
        qos: int,
        published: bool,
        skipped_reason: str | None = None,
        detail: str | None = None,
    ) -> None:
        if published:
            _journal_message(topic, payload_bytes, detail)
        self._append(
            TelemetryEvent(
                ts=time(),
                kind="mqtt_posting",
                request_type=topic,
                target=topic,
                status="published" if published else "skipped",
                payload_bytes=payload_bytes,
                retain=retain,
                qos=qos,
                error=skipped_reason,
                detail=truncate_detail(detail),
            )
        )

    def snapshot(
        self,
        *,
        periods_seconds: dict[str, int] | None = None,
        recent_limit: int = 100,
    ) -> dict[str, Any]:
        periods = periods_seconds or DEFAULT_PERIODS_SECONDS
        now = time()
        with self._lock:
            self._prune_locked(now)
            events = list(self._events)

        return {
            "ok": True,
            "generated_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "retention_seconds": self._retention_seconds,
            "stored_events": len(events),
            "periods": self._summaries(events, now, periods),
            "recent": [event.to_dict() for event in events[-recent_limit:]][::-1],
        }

    def events(
        self,
        *,
        period_label: str = "1h",
        kind: str | None = None,
        request_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
        periods_seconds: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        periods = periods_seconds or DEFAULT_PERIODS_SECONDS
        now = time()
        cutoff = now - periods.get(period_label, periods["1h"])
        with self._lock:
            self._prune_locked(now)
            filtered = [
                event
                for event in self._events
                if event.ts >= cutoff
                and (kind is None or event.kind == kind)
                and (request_type is None or event.request_type == request_type)
            ]

        ordered = list(reversed(filtered))
        page = ordered[offset : offset + limit]
        return {
            "ok": True,
            "generated_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "period": period_label,
            "kind": kind,
            "request_type": request_type,
            "total": len(ordered),
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < len(ordered) else None,
            "items": [event.to_dict() for event in page],
        }

    def _append(self, event: TelemetryEvent) -> None:
        now = time()
        with self._lock:
            self._prune_locked(now)
            self._events.append(event)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._retention_seconds
        while self._events and self._events[0].ts < cutoff:
            self._events.popleft()

    @staticmethod
    def _summaries(events: list[TelemetryEvent], now: float, periods: dict[str, int]) -> dict[str, Any]:
        """All periods in one pass from the newest event back, because every period contains the shorter ones."""
        waiting = sorted(periods.items(), key=lambda period: period[1], reverse=True)
        spotify, mqtt = _Totals(), _Totals()
        done: dict[str, Any] = {}

        def finish() -> None:
            label, _ = waiting.pop()
            done[label] = {
                "total_events": spotify.count + mqtt.count,
                "spotify_api_requests": spotify.summary(),
                "mqtt_postings": mqtt.summary(),
            }

        for event in reversed(events):
            while waiting and event.ts < now - waiting[-1][1]:
                finish()
            if not waiting:
                break
            (spotify if event.kind == "spotify_api_request" else mqtt).add(event)
        while waiting:
            finish()
        return {label: done[label] for label in periods}


def percentile(values: Iterable[float], share: float) -> float | None:
    """The smallest value that at least this share of the values does not exceed."""
    ordered = sorted(values)
    return round(ordered[max(0, ceil(share * len(ordered)) - 1)], 2) if ordered else None


class CommandClock:
    """When a running command reached each step, in ms since it arrived."""

    def __init__(self, command_type: Any, arrived_at: float) -> None:
        self.type = str(command_type or "unknown")[:40]
        self._arrived_at = arrived_at
        self._sent_at: float | None = None
        self.steps: dict[str, float] = {}

    def note(self, step: str) -> None:
        """Only the first time counts. A command can need several requests and get two answers."""
        self.steps.setdefault(step, (monotonic() - self._arrived_at) * 1000)

    def request_sent(self) -> None:
        if self._sent_at is None:
            self._sent_at = monotonic()
            self.note("sent")

    def request_accepted(self) -> None:
        if self._sent_at is not None and "spotify" not in self.steps:
            self.steps["spotify"] = (monotonic() - self._sent_at) * 1000


running_command: ContextVar[CommandClock | None] = ContextVar("running_command_clock", default=None)


def note_command_step(step: str) -> None:
    clock = running_command.get()
    if clock is not None:
        clock.note(step)


class CommandTimes:
    """How long the last commands took, by type and step.

    `turn`: until the commands before it were done. `sent`: until the first request that changes something left.
    `spotify`: from there until Spotify accepted it. `answered`: until the first answer to the sender.
    `confirmed`: until the player showed the change.
    """

    STEPS = ("turn", "sent", "spotify", "answered", "confirmed")

    def __init__(self) -> None:
        self._commands: dict[str, deque[dict[str, float]]] = {}

    def add(self, clock: CommandClock) -> None:
        if clock.type not in self._commands and len(self._commands) >= 40:
            return
        self._commands.setdefault(clock.type, deque(maxlen=COMMANDS_KEPT)).append(clock.steps)

    def summary(self) -> dict[str, Any]:
        answer: dict[str, Any] = {}
        for command_type, commands in sorted(self._commands.items()):
            row: dict[str, Any] = {"count": len(commands)}
            for step in self.STEPS:
                times = [steps[step] for steps in commands if step in steps]
                if times:
                    row[step] = {"count": len(times), "p50_ms": percentile(times, 0.5), "p95_ms": percentile(times, 0.95)}
            answer[command_type] = row
        return answer


class _Totals:
    """Counts by type of request or topic. The events come with the newest one first."""

    def __init__(self) -> None:
        self.count = 0
        self._rows: dict[str, _Row] = {}

    def add(self, event: TelemetryEvent) -> None:
        self.count += 1
        row = self._rows.get(event.request_type)
        if row is None:
            row = self._rows[event.request_type] = _Row(event)
        row.add(event)

    def summary(self) -> dict[str, Any]:
        rows = {name: row.summary() for name, row in sorted(self._rows.items())}
        return {
            "total": self.count,
            **{key: sum(row[key] for row in rows.values()) for key in ("ok", "errors", "skipped", "cancelled")},
            "by_type": rows,
        }


class _Row:
    def __init__(self, newest: TelemetryEvent) -> None:
        self._newest = newest
        self._counts = {"count": 0, "ok": 0, "errors": 0, "skipped": 0, "cancelled": 0}
        self._latencies: list[float] = []

    def add(self, event: TelemetryEvent) -> None:
        self._counts["count"] += 1
        self._counts[COUNTED_AS.get(event.status, "errors")] += 1
        # The time of a cancelled request says how long somebody waited, not how long Spotify took.
        if event.latency_ms is not None and event.status != "cancelled":
            self._latencies.append(event.latency_ms)

    def summary(self) -> dict[str, Any]:
        latencies = self._latencies
        return self._counts | {
            "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "p50_latency_ms": percentile(latencies, 0.5),
            "p95_latency_ms": percentile(latencies, 0.95),
            "last_at": datetime.fromtimestamp(self._newest.ts, UTC).isoformat(),
            "last_status": self._newest.status,
            "last_status_code": self._newest.status_code,
            "last_error": self._newest.error,
        }


def _journal_message(topic: str, payload_bytes: int, text: str | None) -> None:
    """Answers and the status in full, other messages by name. The heartbeat says nothing new."""
    leaf = topic.rsplit("/", 1)[-1]
    if leaf in ("freshness", "knob_report"):
        return
    if leaf.endswith("_result"):
        answer = readable(text)
        failed = isinstance(answer, dict) and (answer.get("ok") is False or answer.get("phase") == "failed")
        journal.record("answer", problem=failed, to=topic, message=answer)
    elif leaf == "status":
        status = readable(text)
        if isinstance(status, dict):
            journal.changed("status", {key: status.get(key) for key in ("status", "message", "last_error", "target")})
    else:
        journal.record("told", topic=topic, bytes=payload_bytes)


telemetry = BridgeTelemetry()
command_times = CommandTimes()


def truncate_detail(value: Any, max_chars: int = 300) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        try:
            value = json.dumps(value, sort_keys=True, ensure_ascii=True)
        except TypeError:
            value = str(value)
    if len(value) <= max_chars:
        return value
    return f"{value[:max_chars]}... [truncated {len(value) - max_chars} chars]"
