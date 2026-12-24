import json
import time

from fastapi.testclient import TestClient

from app import main, runtime
from app import healthcheck


def live():
    response = TestClient(main.app).get("/health/live")
    return response.status_code, response.json()["problems"]


def test_live_is_healthy_without_credentials_and_without_mqtt():
    assert live() == (200, [])


def test_live_reports_a_stopped_poller(monkeypatch):
    class Configured:
        spotify_configured = True

    monkeypatch.setattr(runtime, "spotify", Configured())
    assert live() == (503, ["playback_poller_stopped"])


def test_live_forgives_a_short_mqtt_outage(monkeypatch):
    monkeypatch.setattr(runtime.settings, "mqtt_enabled", True)
    monkeypatch.setattr(runtime.broker, "mqtt_connected", False)
    monkeypatch.setattr(runtime.broker, "last_mqtt_disconnect_monotonic", time.monotonic() - 60)
    assert live() == (200, [])

    monkeypatch.setattr(runtime.broker, "last_mqtt_disconnect_monotonic", time.monotonic() - 600)
    assert live() == (503, ["mqtt_disconnected"])


def test_healthcheck_command(monkeypatch, capsys):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return json.dumps(self.payload).encode()

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", lambda *_, **__: Response({"ok": True}))
    assert healthcheck.main() == 0
    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", lambda *_, **__: Response({"ok": False}))
    assert healthcheck.main() == 1

    def refuse(*_, **__):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(healthcheck.urllib.request, "urlopen", refuse)
    assert healthcheck.main() == 1
    assert "refused" in capsys.readouterr().out
