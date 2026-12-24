import json

import httpx
import pytest

from app import command_flow, device_targets, runtime
from app.broker import ConnectionBroker
from app.config import Settings
from app.errors import STABLE_ERROR_CODES, DeviceNotSafeForControl, error_code_for_exception
from app.models import PlaybackSnapshot
from app.mqtt_contract import MQTT_KNOB_FEATURES
from app.spotify import SpotifyAuthNotConfigured, SpotifyNotConfigured


def spotify_error(status, *, url="https://api.spotify.com/v1/me/player/play", body=None):
    request = httpx.Request("PUT", url)
    return httpx.HTTPStatusError(
        f"error {status}", request=request, response=httpx.Response(status, json=body or {}, request=request)
    )


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (spotify_error(429), "spotify_busy"),
        (spotify_error(503), "spotify_busy"),
        (spotify_error(404, body={"error": {"message": "Device not found"}}), "device_gone"),
        (spotify_error(404, body={"error": {"reason": "NO_ACTIVE_DEVICE"}}), "device_gone"),
        (spotify_error(404, body={"error": {"message": "Resource not found"}}), "failed"),
        (spotify_error(404, url="https://api.spotify.com/v1/playlists/x"), "failed"),
        (spotify_error(403), "not_allowed"),
        (spotify_error(401), "needs_login"),
        (spotify_error(400, url="https://accounts.spotify.com/api/token"), "needs_login"),
        (spotify_error(500, url="https://accounts.spotify.com/api/token"), "spotify_busy"),
        (SpotifyNotConfigured("no token"), "needs_login"),
        (SpotifyAuthNotConfigured("no client"), "needs_login"),
        (httpx.ConnectError("no route"), "not_connected"),
        (httpx.ReadTimeout("slow"), "not_connected"),
        (device_targets.TargetNotReadyForLiveControl("next", {"risks": ["target_not_found"]}), "device_gone"),
        (device_targets.TargetNotReadyForLiveControl("next", {"risks": ["zero_volume"]}), "not_allowed"),
        (DeviceNotSafeForControl("transfer", ["restricted_device"]), "not_allowed"),
        (DeviceNotSafeForControl("transfer", ["target_not_found", "missing_device_id"]), "device_gone"),
        (RuntimeError("bug"), "failed"),
    ],
)
def test_exceptions_map_to_stable_codes(exc, code):
    assert code in STABLE_ERROR_CODES
    assert error_code_for_exception(exc) == code


def test_the_code_list_is_the_contract():
    assert set(STABLE_ERROR_CODES) == {
        "spotify_busy",
        "device_gone",
        "not_connected",
        "needs_login",
        "not_allowed",
        "failed",
    }
    assert "error_codes" in MQTT_KNOB_FEATURES


class FakeMqtt:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, json.loads(payload)))


async def command_result(handler):
    broker = ConnectionBroker(Settings(MQTT_ENABLED=True, _env_file=None))
    broker._mqtt_client = mqtt = FakeMqtt()
    broker.set_mqtt_command_handler(handler)
    await broker._handle_mqtt_message("rotary/knob/command", '{"type":"next","request_id":"r1"}')
    return broker, mqtt.published[-1][1]


@pytest.mark.asyncio
async def test_command_result_carries_the_code():
    async def handler(_):
        raise spotify_error(429)

    broker, result = await command_result(handler)

    assert result["ok"] is False
    assert result["error"] == "error 429"
    assert result["error_envelope"] == {
        "code": "spotify_busy",
        "type": "HTTPStatusError",
        "message": "error 429",
        "source": "mqtt_command",
    }
    assert broker.last_error_code == "spotify_busy"


@pytest.mark.asyncio
async def test_every_failed_result_gets_an_envelope():
    async def handler(_):
        return {"ok": False, "error": "command state did not converge: track_unchanged"}

    _, result = await command_result(handler)

    assert result["error_envelope"]["code"] == "failed"
    assert result["error_envelope"]["message"] == result["error"]


@pytest.mark.asyncio
async def test_unsupported_volume_is_not_allowed(monkeypatch):
    monkeypatch.setattr(runtime.broker, "current_state", PlaybackSnapshot(volume_control_supported=False))

    result = await command_flow.handle_mqtt_command({"type": "volume_set", "volume_percent": 10})

    assert result["error_envelope"]["code"] == "not_allowed"


def test_an_unusable_spotify_answer_is_not_blamed_on_a_client():
    broker = ConnectionBroker(Settings(_env_file=None))

    broker.mark_spotify_error(json.JSONDecodeError("bad", "", 0))

    assert broker.last_error_code == "failed"
