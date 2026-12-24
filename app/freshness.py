"""Tells the knob how old the playback information is.

The knob calls its screen stale when nothing arrives for a while, whatever the payload says. That is
why nothing is published while Spotify checks fail or are overdue: silence is the honest signal.
"""

import json
import time
from collections.abc import Callable
from typing import Any

from .broker import ConnectionBroker
from .mqtt_contract import MQTT_KNOB_SCHEMA_VERSION


MIN_INTERVAL_SECONDS = 5.0
HEARTBEAT_SECONDS = 28.0  # Under the promised 30 s, with room for the one-second tick.
OVERDUE_GRACE_SECONDS = 10.0


class FreshnessPublisher:
    def __init__(
        self,
        broker: ConnectionBroker,
        *,
        next_check_seconds: Callable[[], float],
        knob_online: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._broker = broker
        self._next_check_seconds = next_check_seconds
        self._knob_online = knob_online
        self._clock = clock
        self._published_at: float | None = None
        self._published_check_ms: int | None = None

    @property
    def topic(self) -> str:
        return self._broker.mqtt_topic("freshness")

    def tick(self) -> bool:
        """Publish when a new check or the heartbeat calls for it. Safe to call as often as wanted."""
        check_ms = self._broker.last_playback_check_at_ms
        if check_ms is None or self._broker.playback_check_ok is not True:
            return False
        if not self._broker.mqtt_connected:
            return False
        now = self._clock()
        elapsed = None if self._published_at is None else now - self._published_at
        if elapsed is not None and elapsed < MIN_INTERVAL_SECONDS:
            return False
        next_check = self._next_check_seconds()
        if next_check < -OVERDUE_GRACE_SECONDS:
            return False
        if check_ms == self._published_check_ms:
            heartbeat_due = elapsed is None or elapsed >= HEARTBEAT_SECONDS
            if not heartbeat_due or not self._knob_online():
                return False
        self._published_at = now
        self._published_check_ms = check_ms
        self._broker.publish_mqtt_text(
            self.topic,
            json.dumps(self._payload(check_ms, next_check), separators=(",", ":")),
            retain=False,
            qos=0,
        )
        return True

    @staticmethod
    def _payload(check_ms: int, next_check: float) -> dict[str, Any]:
        return {
            "schema_version": MQTT_KNOB_SCHEMA_VERSION,
            "as_of_ms": check_ms,
            "next_check_s": max(1, round(next_check)),
            "ok": True,
        }
