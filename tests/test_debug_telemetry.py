from fastapi.testclient import TestClient

from app import device_targets, runtime
from app.store import TargetDevice
from app.main import app
from app.telemetry import BridgeTelemetry, telemetry


def test_bridge_build_info_reads_baked_build_file(monkeypatch, tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    main_file = app_dir / "main.py"
    main_file.write_text("", encoding="utf-8")
    (app_dir / "_build.json").write_text(
        '{"commit":"image-commit","ref":"main","source":"git"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime, "__file__", str(main_file))
    monkeypatch.setattr(runtime.settings, "bridge_build_commit", "")
    monkeypatch.setattr(runtime.settings, "bridge_build_ref", "")
    monkeypatch.setattr(runtime.settings, "bridge_build_source", "")

    assert runtime.bridge_build_info() == {
        "commit": "image-commit",
        "ref": "main",
        "source": "git",
    }


def test_bridge_build_info_prefers_environment_over_baked_file(monkeypatch, tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    main_file = app_dir / "main.py"
    main_file.write_text("", encoding="utf-8")
    (app_dir / "_build.json").write_text(
        '{"commit":"image-commit","ref":"main","source":"git"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime, "__file__", str(main_file))
    monkeypatch.setattr(runtime.settings, "bridge_build_commit", "env-commit")
    monkeypatch.setattr(runtime.settings, "bridge_build_ref", "deploy")
    monkeypatch.setattr(runtime.settings, "bridge_build_source", "environment")

    assert runtime.bridge_build_info() == {
        "commit": "env-commit",
        "ref": "deploy",
        "source": "environment",
    }


def test_telemetry_summarizes_spotify_and_mqtt_by_period_and_type():
    recorder = BridgeTelemetry(max_events=100, retention_seconds=604800)

    recorder.record_spotify_api(
        method="GET",
        path="/me/player",
        status_code=200,
        latency_ms=42.5,
        wait_seconds=0,
        retry_after=None,
        detail='{"is_playing":true}',
    )
    recorder.record_spotify_api(
        method="POST",
        path="/me/player/next",
        status_code=204,
        latency_ms=31,
        wait_seconds=0,
        retry_after=None,
    )
    recorder.record_mqtt_publish(
        topic="rotary/kitchen/state",
        payload_kind="json",
        payload_bytes=128,
        retain=True,
        qos=1,
        published=True,
    )
    recorder.record_mqtt_publish(
        topic="rotary/kitchen/state",
        payload_kind="json",
        payload_bytes=128,
        retain=True,
        qos=1,
        published=False,
        skipped_reason="duplicate_retained_payload",
    )

    snapshot = recorder.snapshot(recent_limit=10)
    period = snapshot["periods"]["1h"]

    assert period["spotify_api_requests"]["total"] == 2
    assert period["spotify_api_requests"]["by_type"]["GET /me/player"]["count"] == 1
    assert period["spotify_api_requests"]["by_type"]["POST /me/player/next"]["last_status_code"] == 204
    assert period["mqtt_postings"]["total"] == 2
    assert period["mqtt_postings"]["by_type"]["rotary/kitchen/state"]["ok"] == 1
    assert period["mqtt_postings"]["by_type"]["rotary/kitchen/state"]["skipped"] == 1

    events = recorder.events(period_label="1h", kind="spotify_api_request", request_type="GET /me/player")
    assert events["total"] == 1
    assert events["items"][0]["detail"] == '{"is_playing":true}'


def test_debug_requests_endpoint_exposes_periods_and_recent_events():
    telemetry.record_spotify_api(
        method="GET",
        path="/unit-test/debug-endpoint",
        status_code=200,
        latency_ms=1,
        wait_seconds=0,
        retry_after=None,
    )

    response = TestClient(app).get("/v1/debug/requests?limit=5")

    assert response.status_code == 200
    payload = response.json()
    assert {"1h", "3h", "6h", "1d", "7d"}.issubset(payload["periods"].keys())
    assert payload["periods"]["1h"]["spotify_api_requests"]["by_type"]["GET /unit-test/debug-endpoint"]["count"] >= 1
    assert len(payload["recent"]) <= 5


def test_debug_events_endpoint_filters_by_period_kind_and_type():
    telemetry.record_mqtt_publish(
        topic="rotary/unit-test/state",
        payload_kind="json",
        payload_bytes=18,
        retain=True,
        qos=1,
        published=True,
        detail='{"state":"ok"}',
    )

    response = TestClient(app).get(
        "/v1/debug/events",
        params={
            "period": "1h",
            "kind": "mqtt_posting",
            "request_type": "rotary/unit-test/state",
            "limit": 10,
            "offset": 0,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["period"] == "1h"
    assert payload["kind"] == "mqtt_posting"
    assert payload["request_type"] == "rotary/unit-test/state"
    assert payload["total"] >= 1
    assert payload["items"][0]["detail"] == '{"state":"ok"}'


def test_health_exposes_consumer_detection_and_current_polling_thresholds():
    response = TestClient(app).get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["spotify_refresh_token_source"] in {"runtime", "environment", "none"}
    assert payload["direct_spotify"]["transport"] == "spotify_web_api"
    assert payload["direct_spotify"]["pairing_supported"] is payload["spotify_auth_configured"]
    assert payload["direct_spotify"]["paired"] is payload["spotify_configured"]
    assert payload["direct_spotify"]["token_source"] in {"runtime", "environment", "none"}
    assert payload["direct_spotify"]["token_secret_exposed"] is False
    assert payload["direct_spotify"]["credential_owner"] == "local_bridge"
    assert "user-library-modify" in payload["direct_spotify"]["requested_scopes"]
    assert "user-library-modify" in payload["direct_spotify"]["required_feature_scopes"]
    assert payload["direct_spotify"]["missing_required_scopes"] == []
    assert payload["direct_spotify"]["scope_issue"] is None
    assert "refresh_token" not in payload["direct_spotify"]
    assert payload["build"]["commit"]
    assert payload["build"]["ref"]
    assert payload["build"]["source"] in {"git", "environment", "unknown"}
    polling = payload["polling"]
    assert polling["mode"] in {"active", "idle"}
    assert isinstance(polling["active_consumers_detected"], bool)
    assert "playback_current_lower_bound_seconds" in polling
    assert "background_current_lower_bound_seconds" in polling
    assert "playlist_current_lower_bound_seconds" in polling
    assert "playback_effective_interval_seconds" in polling
    assert "background_effective_interval_seconds" in polling
    assert "playlist_effective_interval_seconds" in polling
    assert payload["mqtt_protocol"]["schema_version"] == 2
    assert payload["mqtt_connected"] is payload["mqtt_connection"]["connected"]
    assert payload["mqtt_connection"]["enabled"] is payload["mqtt_enabled"]
    assert payload["mqtt_connection"]["client_configured"] in {True, False}
    assert "last_connect_at" in payload["mqtt_connection"]
    assert "last_disconnect_at" in payload["mqtt_connection"]
    assert "last_disconnect_reason" in payload["mqtt_connection"]
    assert "command_device_refresh_result" in payload["mqtt_protocol"]["features"]
    assert payload["backend_capabilities"]["backend"] == "local_spotify_bridge"
    assert payload["backend_capabilities"]["transport"] == "spotify_web_api"
    assert payload["backend_capabilities"]["architecture"]["role"] == "lan_spotify_web_api_proxy"
    assert payload["backend_capabilities"]["architecture"]["control_plane"] == "bridge"
    assert payload["backend_capabilities"]["architecture"]["client_contract"] == "mqtt_retained_state_and_rpc"
    assert payload["backend_capabilities"]["architecture"]["recommended_client_transport"] == "mqtt"
    assert payload["backend_capabilities"]["architecture"]["on_device_direct_transport"] == "not_available"
    assert payload["backend_capabilities"]["architecture"]["direct_spotify_bridge_proxy"] is True
    assert payload["backend_capabilities"]["architecture"]["direct_spotify_on_device"] is False
    assert (
        payload["backend_capabilities"]["architecture"]["direct_spotify_migration_next"]
        == "firmware_token_refresh_and_playback_commands"
    )
    assert payload["backend_capabilities"]["architecture"]["profile_model"] == "profile_registry"
    assert payload["backend_capabilities"]["architecture"]["multi_profile_selection"] is True
    assert payload["backend_capabilities"]["architecture"]["multi_profile_selection_blocker"] == ""
    assert payload["backend_capabilities"]["architecture"]["active_profile_id"] == "default"
    assert payload["backend_capabilities"]["architecture"]["profile_registry"]["profiles"][0]["id"] == "default"
    assert payload["backend_capabilities"]["library"]["recent_tracks"] is True
    assert payload["backend_capabilities"]["devices"]["readiness"] is True
    assert "zero_volume" in payload["backend_capabilities"]["devices"]["readiness_contract"]["risk_taxonomy"]
    assert "seek" in payload["backend_capabilities"]["devices"]["readiness_contract"]["guarded_commands"]
    assert payload["backend_capabilities"]["devices"]["readiness_contract"]["volume_set_guard"] == "allowed_to_fix_zero_volume_target"
    assert payload["backend_capabilities"]["art"]["rgb565"] is True
    assert "mqtt_commands" in payload
    assert "consumer_idle_explanation" in payload
    assert "reason" in payload["consumer_idle_explanation"]


def test_health_surfaces_spotify_library_write_403_as_scope_recovery_issue():
    previous_result = runtime.broker.last_mqtt_command_result
    try:
        runtime.broker.last_mqtt_command_result = {
            "ok": False,
            "command": "save_current_track",
            "request_id": "like-1",
            "error": "Client error '403 Forbidden' for url 'https://api.spotify.com/v1/me/tracks?ids=track-1'",
            "error_envelope": {
                "type": "HTTPStatusError",
                "message": "Client error '403 Forbidden' for url 'https://api.spotify.com/v1/me/tracks?ids=track-1'",
                "source": "mqtt_command",
            },
        }
        response = TestClient(app).get("/health")
    finally:
        runtime.broker.last_mqtt_command_result = previous_result

    assert response.status_code == 200
    direct = response.json()["direct_spotify"]
    assert direct["missing_required_scopes"] == ["user-library-modify"]
    assert direct["scope_issue"] == {
        "code": "spotify_library_write_forbidden",
        "title": "Spotify library access denied",
        "detail": "Spotify rejected the Like/Unlike library-write request.",
        "recovery_action": "Open /v1/auth/login and grant library access again.",
    }


def test_health_exposes_cached_target_readiness(monkeypatch):
    previous_cached = device_targets.cached_devices
    device_targets.cached_devices = [{"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": False}]
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-1"))
    try:
        response = TestClient(app).get("/health")
    finally:
        device_targets.cached_devices = previous_cached

    assert response.status_code == 200
    readiness = response.json()["target_readiness"]
    assert readiness["resolved_device_id"] == "speaker-1"
    assert readiness["safe_for_live_control"] is True
    assert readiness["ready_for_live_control"] is False
    assert readiness["active"] is False
    assert readiness["volume_control_supported"] is False
    assert readiness["risks"] == ["inactive_device", "volume_unavailable"]


def test_health_exposes_recent_mqtt_command_status(monkeypatch):
    previous_enabled = runtime.settings.mqtt_enabled
    previous_command = runtime.broker.last_mqtt_command
    previous_command_at = runtime.broker.last_mqtt_command_at
    previous_result = runtime.broker.last_mqtt_command_result
    previous_result_at = runtime.broker.last_mqtt_command_result_at
    try:
        monkeypatch.setattr(runtime.settings, "mqtt_enabled", True)
        runtime.broker.mark_mqtt_command_received({"request_id": "knob-3", "type": "pause"})
        runtime.broker.mark_mqtt_command_result(
            {
                "ok": True,
                "request_id": "knob-3",
                "command": "pause",
                "state_version": 42,
                "published_state": True,
                "state_refresh_ok": True,
                "state_publish_forced": True,
                "queue_status_published": True,
                "queue_status_source": "retained_state_adjacent_tracks",
                "device_refresh_ok": True,
                "published_devices": True,
                "playback_affecting": True,
            }
        )

        response = TestClient(app).get("/health")
    finally:
        monkeypatch.setattr(runtime.settings, "mqtt_enabled", previous_enabled)
        runtime.broker.last_mqtt_command = previous_command
        runtime.broker.last_mqtt_command_at = previous_command_at
        runtime.broker.last_mqtt_command_result = previous_result
        runtime.broker.last_mqtt_command_result_at = previous_result_at

    assert response.status_code == 200
    commands = response.json()["mqtt_commands"]
    assert commands["last_command"] == {"type": "pause", "request_id": "knob-3"}
    assert commands["last_command_at"] is not None
    assert commands["last_result"] == {
        "ok": True,
        "command": "pause",
        "request_id": "knob-3",
        "error": None,
        "error_envelope": None,
        "state_version": 42,
        "published_state": True,
        "state_refresh_ok": True,
        "state_publish_forced": True,
        "queue_status_published": True,
        "queue_status_source": "retained_state_adjacent_tracks",
        "device_refresh_ok": True,
        "published_devices": True,
            "playback_affecting": True,
            "phase": None,
            "state_confirmed": None,
            "confirmation_reason": None,
            "convergence_ms": None,
            "observed_playing": None,
            "observed_track_id": None,
            "observed_track_uri": None,
            "observed_device_id": None,
            "ignored": None,
        "reason": None,
        "idempotent_replay": None,
        "received_at": None,
        "completed_at": None,
        "latency_ms": None,
    }
    assert commands["last_result_at"] is not None
    assert commands["cached_result_count"] >= 0
    assert "cached_request_result_count" in commands
    assert "recent" in commands


def test_health_explains_idle_decision_and_retained_payloads(monkeypatch):
    previous_enabled = runtime.settings.mqtt_enabled
    previous_activity = runtime.broker.last_mqtt_activity
    previous_activity_at = runtime.broker.last_mqtt_activity_at
    previous_retained = runtime.broker._mqtt_retained_payloads.copy()
    try:
        monkeypatch.setattr(runtime.settings, "mqtt_enabled", True)
        runtime.broker.last_mqtt_activity = {"source": "availability", "online": False}
        runtime.broker.last_mqtt_activity_at = "2026-07-13T00:00:00+00:00"
        runtime.broker._mqtt_retained_payloads.clear()
        runtime.broker._mqtt_retained_payloads["rotary/kitchen/state"] = {
            "topic": "rotary/kitchen/state",
            "topic_key": "state",
            "payload_kind": "json",
            "payload_bytes": 42,
            "fingerprint": "hash:state",
            "published": True,
            "updated_at": "2026-07-13T00:00:01+00:00",
            "preview": '{"ok":true}',
        }

        response = TestClient(app).get("/health")
    finally:
        monkeypatch.setattr(runtime.settings, "mqtt_enabled", previous_enabled)
        runtime.broker.last_mqtt_activity = previous_activity
        runtime.broker.last_mqtt_activity_at = previous_activity_at
        runtime.broker._mqtt_retained_payloads.clear()
        runtime.broker._mqtt_retained_payloads.update(previous_retained)

    assert response.status_code == 200
    payload = response.json()
    assert payload["consumer_idle_explanation"]["reason"] == "mqtt_availability_offline"
    assert payload["consumer_idle_explanation"]["mqtt_offline"] is True
    assert payload["mqtt_retained"][0]["topic_key"] == "state"


def test_health_explains_recent_mqtt_command_and_request_activity(monkeypatch):
    previous_enabled = runtime.settings.mqtt_enabled
    previous_activity = runtime.broker.last_mqtt_activity
    previous_activity_at = runtime.broker.last_mqtt_activity_at
    try:
        monkeypatch.setattr(runtime.settings, "mqtt_enabled", True)
        runtime.broker.mark_mqtt_activity(source="command", payload={"type": "pause", "request_id": "knob-pause-1"})

        response = TestClient(app).get("/health")

        assert response.status_code == 200
        payload = response.json()
        idle = payload["consumer_idle_explanation"]
        assert idle["active"] is True
        assert idle["reason"] == "recent_mqtt_command_activity"
        assert idle["mqtt_active"] is True
        assert idle["mqtt_last_activity_source"] == "command"

        runtime.broker.mark_mqtt_activity(source="request", payload={"type": "library_page", "request_id": "knob-list-1"})

        response = TestClient(app).get("/health")

        assert response.status_code == 200
        payload = response.json()
        idle = payload["consumer_idle_explanation"]
        assert idle["active"] is True
        assert idle["reason"] == "recent_mqtt_request_activity"
        assert idle["mqtt_active"] is True
        assert idle["mqtt_last_activity_source"] == "request"
    finally:
        monkeypatch.setattr(runtime.settings, "mqtt_enabled", previous_enabled)
        runtime.broker.last_mqtt_activity = previous_activity
        runtime.broker.last_mqtt_activity_at = previous_activity_at


def test_debug_dashboard_serves_html():
    response = TestClient(app).get("/debug")

    assert response.status_code == 200
    assert "Local Spotify Bridge Setup Console" in response.text
    assert "Backend Setup" in response.text
    assert "Backend setup tabs" in response.text
    assert 'data-setup-tab="spotify"' in response.text
    assert 'data-setup-tab="mqtt"' in response.text
    assert 'data-setup-tab="diagnostics"' in response.text
    assert 'data-setup-pane="spotify"' in response.text
    assert 'data-setup-pane="mqtt"' in response.text
    assert 'data-setup-pane="diagnostics"' in response.text
    assert "Spotify Bridge" in response.text
    assert "MQTT Knob" in response.text
    assert "setSetupTab" in response.text
    assert "/v1/debug/status" in response.text
    assert "/v1/debug/events" in response.text
    assert "Last MQTT Command" in response.text
    assert "Spotify Web API" in response.text
    assert "Target Readiness" in response.text
    assert "Backend Contract" in response.text
    assert "Consumer Decision" in response.text
    assert "MQTT Command / Request History" in response.text
    assert "Retained MQTT Payloads" in response.text
    assert "spotifyConnectionDetail" in response.text
    assert "credential owner " in response.text
    assert "token secret exposed " in response.text
    assert "direct_spotify" in response.text
    assert "spotifyDisconnect" in response.text
    assert "targetReadinessDetail" in response.text
    assert "targetReadinessMeta" in response.text
    assert "backendContractDetail" in response.text
    assert "backendContractMeta" in response.text
    assert "setupDiagnosticsDetail" in response.text
    assert "command device refresh " in response.text
    assert "command_device_refresh_result" in response.text
    assert "/v1/auth/token" in response.text
    assert "mqttRetainedRows" in response.text
    assert "consumerReasonDetail" in response.text
    assert "mqttHistoryRows" in response.text
    assert "lastCommandDetail" in response.text
    assert "commandResultBits" in response.text
    assert "state refresh " in response.text
    assert "device refresh " in response.text
    assert "devices published" in response.text
    assert "playback " in response.text
    assert "payload-toggle" in response.text
    assert "payload-row" in response.text
    assert "table-layout: fixed" in response.text
