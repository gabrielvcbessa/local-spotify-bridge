"""Home Assistant MQTT discovery for the knob and the bridge.

Only the bridge publishes discovery. Knob entities read the knob's own topics, so they show what the
device reported. Nothing here is guessed: unknown values stay unknown.
"""

import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from .broker import ConnectionBroker
from .config import Settings
from .store import RuntimeStore


BUTTON_COMMANDS = {
    "play_pause": ("Play/Pause", "mdi:play-pause"),
    "next": ("Next track", "mdi:skip-next"),
    "previous": ("Previous track", "mdi:skip-previous"),
}
# Without a change in health, refresh the timestamps rarely: Home Assistant records every update.
STATE_REFRESH_SECONDS = 60.0


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_") or "bridge"


class HomeAssistantDiscovery:
    def __init__(
        self,
        settings: Settings,
        broker: ConnectionBroker,
        store: RuntimeStore,
        *,
        spotify_configured: Callable[[], bool],
        build_commit: Callable[[], str],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._broker = broker
        self._store = store
        self._spotify_configured = spotify_configured
        self._build_commit = build_commit
        self._clock = clock
        self._knob_report_at: datetime | None = None
        self._published_knob_report_at: datetime | None = None
        self._last_state_key: tuple[Any, ...] | None = None
        self._last_state_at: float | None = None

    @property
    def enabled(self) -> bool:
        return self._settings.home_assistant_discovery_enabled

    def _topic(self, leaf: str) -> str:
        return f"{self._settings.mqtt_topic_prefix.strip('/')}/{leaf}"

    @property
    def availability_topic(self) -> str:
        return self._topic("availability")

    @property
    def bridge_state_topic(self) -> str:
        return self._topic("bridge_state")

    @property
    def knob_report_topic(self) -> str:
        return self._topic("knob_report")

    @property
    def command_topic(self) -> str:
        return self._topic("ha/command")

    @property
    def command_result_topic(self) -> str:
        return self._topic("ha/command_result")

    def register(self) -> None:
        """Attach to the broker. Call before it connects, because the last will is part of that."""
        self._broker.add_mqtt_connect_hook(self.on_connect)
        if not self.enabled:
            return
        self._broker.set_mqtt_last_will(self.availability_topic, "offline")
        self._broker.add_mqtt_topic_handler(self._broker.mqtt_topic("telemetry"), self.on_knob_telemetry)
        self._broker.add_mqtt_topic_handler(self.command_topic, self.on_button)

    async def on_connect(self) -> None:
        wanted = self.config_payloads() if self.enabled else {}
        # The stored list covers an old prefix or device id; the current topics cover a lost store.
        known = set(self._store.get_home_assistant_topics()) | set(self.config_payloads())
        for topic in sorted(known - set(wanted)):
            self._broker.publish_mqtt_text(topic, "", retain=True)
        if not self.enabled:
            for topic in (self.availability_topic, self.bridge_state_topic, self.knob_report_topic):
                self._broker.publish_mqtt_text(topic, "", retain=True)
            self._store.set_home_assistant_topics([])
            return
        # Remember first: after a crash in between, the next start can still clean everything up.
        self._store.set_home_assistant_topics(sorted(wanted))
        for topic, payload in wanted.items():
            self._broker.publish_mqtt_text(topic, json.dumps(payload, separators=(",", ":")), retain=True)
        self._broker.publish_mqtt_text(self.availability_topic, "online", retain=True)
        self._last_state_key = None
        self._published_knob_report_at = None
        self.tick()

    async def on_knob_telemetry(self, payload: str, retained: bool) -> None:
        # A retained report is of unknown age, so it must not look like a new one.
        if not retained and payload.strip():
            self._knob_report_at = datetime.now(UTC)
            self.tick()

    async def on_button(self, payload: str, retained: bool) -> None:
        command_type = payload.strip()
        # A retained press would repeat after every reconnect.
        if retained or command_type not in BUTTON_COMMANDS:
            return
        await self._broker.execute_command(
            {"type": command_type, "request_id": f"ha-{uuid4().hex}"},
            result_topic=self.command_result_topic,
        )

    def tick(self) -> None:
        if not self.enabled or not self._broker.mqtt_connected:
            return
        if self._knob_report_at is not None and self._knob_report_at != self._published_knob_report_at:
            self._published_knob_report_at = self._knob_report_at
            self._broker.publish_mqtt_text(
                self.knob_report_topic, self._knob_report_at.isoformat(timespec="seconds"), retain=True
            )
        check_ms = self._broker.last_playback_check_at_ms
        connected = (
            None
            if self._spotify_configured() and self._broker.playback_check_ok is None
            else bool(self._spotify_configured() and self._broker.playback_check_ok)
        )
        key = (connected, self._broker.last_error_code, check_ms is None)
        now = self._clock()
        refresh_due = self._last_state_at is None or now - self._last_state_at >= STATE_REFRESH_SECONDS
        if key == self._last_state_key and not refresh_due:
            return
        self._last_state_key = key
        self._last_state_at = now
        state = {
            "spotify_connected": connected,
            "last_check_at": (
                datetime.fromtimestamp(check_ms / 1000, UTC).isoformat(timespec="seconds") if check_ms else None
            ),
            "last_error_code": self._broker.last_error_code or "none",
        }
        self._broker.publish_mqtt_text(
            self.bridge_state_topic, json.dumps(state, separators=(",", ":")), retain=True
        )

    def config_payloads(self) -> dict[str, dict[str, Any]]:
        """Discovery topic -> payload. Unique ids must never change, or entities lose their history."""
        bridge_id = slug(self._settings.mqtt_topic_prefix)
        knob_id = slug(f"{self._settings.mqtt_knob_topic_prefix}_{self._settings.mqtt_knob_device_id}")
        telemetry = self._broker.mqtt_topic("telemetry")
        bridge_online = {
            "topic": self.availability_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
        }
        origin = {"name": "local-spotify-bridge", "sw_version": self._build_commit()[:12]}
        bridge_device = {
            "identifiers": [bridge_id],
            "name": "Spotify bridge",
            "manufacturer": "local-spotify-bridge",
            "model": "MQTT bridge",
            "sw_version": self._build_commit()[:12],
        }
        knob_device = {
            "identifiers": [f"{bridge_id}_{knob_id}"],
            "name": "Spotify knob",
            "manufacturer": "M5Stack",
            "model": "M5 StopWatch",
            "via_device": bridge_id,
        }
        diagnostic = {"entity_category": "diagnostic"}
        entities: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
            (
                "sensor",
                "battery",
                knob_device,
                {
                    "name": "Battery",
                    "state_topic": telemetry,
                    "value_template": "{{ value_json.battery_level | default('None') }}",
                    "device_class": "battery",
                    "state_class": "measurement",
                    "unit_of_measurement": "%",
                },
            ),
            (
                "binary_sensor",
                "charging",
                knob_device,
                {
                    "name": "Charging",
                    "state_topic": telemetry,
                    "value_template": (
                        "{{ 'None' if value_json.charging is not defined "
                        "else ('ON' if value_json.charging else 'OFF') }}"
                    ),
                    "device_class": "battery_charging",
                },
            ),
            (
                "sensor",
                "signal",
                knob_device,
                {
                    "name": "Wi-Fi signal",
                    "state_topic": telemetry,
                    # The firmware reports 0 while Wi-Fi is down.
                    "value_template": (
                        "{% set rssi = value_json.rssi | default(value_json.wifi_rssi | default(0)) %}"
                        "{{ rssi if rssi else 'None' }}"
                    ),
                    "device_class": "signal_strength",
                    "state_class": "measurement",
                    "unit_of_measurement": "dBm",
                    **diagnostic,
                },
            ),
            (
                "binary_sensor",
                "online",
                knob_device,
                {
                    "name": "Online",
                    "state_topic": self._broker.mqtt_topic("availability"),
                    "value_template": "{{ 'ON' if value_json.online | default(false) else 'OFF' }}",
                    "device_class": "connectivity",
                    **diagnostic,
                },
            ),
            (
                "sensor",
                "firmware",
                knob_device,
                {
                    "name": "Firmware version",
                    "state_topic": telemetry,
                    "value_template": "{{ value_json.fw | default('None') }}",
                    "icon": "mdi:chip",
                    **diagnostic,
                },
            ),
            (
                "sensor",
                "last_report",
                knob_device,
                {
                    "name": "Last report",
                    "state_topic": self.knob_report_topic,
                    "device_class": "timestamp",
                    "availability": [bridge_online],
                    **diagnostic,
                },
            ),
            (
                "binary_sensor",
                "online",
                bridge_device,
                {
                    "name": "Online",
                    "state_topic": self.availability_topic,
                    "payload_on": "online",
                    "payload_off": "offline",
                    "device_class": "connectivity",
                    **diagnostic,
                },
            ),
            (
                "binary_sensor",
                "spotify_connected",
                bridge_device,
                {
                    "name": "Spotify connected",
                    "state_topic": self.bridge_state_topic,
                    "value_template": (
                        "{{ 'None' if value_json.spotify_connected is none "
                        "else ('ON' if value_json.spotify_connected else 'OFF') }}"
                    ),
                    "device_class": "connectivity",
                    "availability": [bridge_online],
                    **diagnostic,
                },
            ),
            (
                "sensor",
                "last_check",
                bridge_device,
                {
                    "name": "Last successful check",
                    "state_topic": self.bridge_state_topic,
                    "value_template": "{{ value_json.last_check_at }}",
                    "device_class": "timestamp",
                    "availability": [bridge_online],
                    **diagnostic,
                },
            ),
            (
                "sensor",
                "last_error",
                bridge_device,
                {
                    "name": "Last error code",
                    "state_topic": self.bridge_state_topic,
                    "value_template": "{{ value_json.last_error_code }}",
                    "icon": "mdi:alert-circle-outline",
                    "availability": [bridge_online],
                    **diagnostic,
                },
            ),
        ]
        for command_type, (name, icon) in BUTTON_COMMANDS.items():
            entities.append(
                (
                    "button",
                    command_type,
                    bridge_device,
                    {
                        "name": name,
                        "command_topic": self.command_topic,
                        "payload_press": command_type,
                        "retain": False,
                        "icon": icon,
                        "availability": [bridge_online],
                    },
                )
            )

        prefix = self._settings.home_assistant_discovery_prefix.strip("/ ") or "homeassistant"
        payloads: dict[str, dict[str, Any]] = {}
        for component, object_id, device, fields in entities:
            node_id = device["identifiers"][0]
            payloads[f"{prefix}/{component}/{node_id}/{object_id}/config"] = {
                "unique_id": f"{node_id}_{object_id}",
                "device": device,
                "origin": origin,
                **fields,
            }
        return payloads
