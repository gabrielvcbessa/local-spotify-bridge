import pytest

from fastapi import HTTPException
from app import artwork, command_flow, device_targets, knob_state, library_payloads, routes_playback, runtime, skips
from app.store import TargetDevice
from app.models import PlaybackCommand, PlaybackSnapshot, SeekCommand, TargetDeviceCommand, TransferPlaybackCommand, VolumeCommand


QUEUE_STATUS_SOURCE = "retained_state_adjacent_tracks"


@pytest.fixture(autouse=True)
def preserve_transport_focused_command_tests(monkeypatch):
    async def fake_refresh_until_command_converged(
        client,
        *,
        command_type,
        command,
        before,
        expected_playing,
        follow_up_delays,
    ):
        _ = (command_type, command, before, expected_playing)
        published = await knob_state.refresh_after_successful_command(client, follow_up_delays=follow_up_delays)
        state_confirmed = published is not False
        return {
            "state_version": runtime.broker.version,
            "published_state": state_confirmed,
            "state_refresh_ok": state_confirmed,
            "state_publish_forced": True,
            "state_confirmed": state_confirmed,
            "confirmation_reason": "transport_test_refresh" if state_confirmed else "state_refresh_failed",
            "convergence_ms": 0.0,
            "observed_playing": None,
            "observed_track_id": None,
            "observed_track_uri": None,
            "observed_device_id": None,
        }

    async def fake_check(client, burst):
        delays = runtime.settings.command_followup_refresh_delays_for(burst.steps[-1])
        published = await knob_state.refresh_after_successful_command(client, follow_up_delays=delays) is not False
        return skips.Check(published, "transport_test_refresh" if published else "state_refresh_failed", published, 0.0)

    monkeypatch.setattr(command_flow, "refresh_until_command_converged", fake_refresh_until_command_converged)
    monkeypatch.setattr(skips, "check", fake_check)


class FakeSpotifyClient:
    def __init__(self) -> None:
        self.calls = 0

    async def current_playback(self) -> PlaybackSnapshot:
        self.calls += 1
        return PlaybackSnapshot(title=f"Song {self.calls}")


class FakeCommandSpotifyClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.spotify_configured = True
        self.device_items: list[dict] = [
            {"id": "speaker-1", "name": "Speaker 1", "is_active": True, "supports_volume": True},
            {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": False},
        ]

    async def play(self, body=None, device_id: str | None = None) -> None:
        self.calls.append(("play", device_id))

    async def pause(self, device_id: str | None = None) -> None:
        self.calls.append(("pause", device_id))

    async def next_track(self, device_id: str | None = None) -> None:
        self.calls.append(("next", device_id))

    async def previous_track(self, device_id: str | None = None) -> None:
        self.calls.append(("previous", device_id))

    async def seek(self, position_ms: int, device_id: str | None = None) -> None:
        self.calls.append(("seek", device_id))

    async def set_volume(self, volume_percent: int, device_id: str | None = None) -> None:
        self.calls.append(("volume", device_id))

    async def set_shuffle(self, enabled: bool, device_id: str | None = None) -> None:
        self.calls.append(("shuffle", device_id))

    async def set_repeat(self, mode: str, device_id: str | None = None) -> None:
        self.calls.append(("repeat", device_id))

    async def transfer_playback(self, device_id: str, play: bool = True) -> None:
        self.calls.append(("transfer", device_id))

    async def save_track(self, track_id: str) -> None:
        self.calls.append(("save_track", track_id))

    async def remove_saved_track(self, track_id: str) -> None:
        self.calls.append(("remove_saved_track", track_id))

    async def devices(self):
        return {"devices": self.device_items}


class FakeDevicesClient:
    def __init__(self) -> None:
        self.devices_calls = 0
        self.playlists_calls = 0
        self.saved_tracks_calls = 0
        self.recent_tracks_calls = 0

    async def devices(self):
        self.devices_calls += 1
        return {
            "devices": [
                {
                    "id": "device-1",
                    "name": "Speaker",
                    "type": "Speaker",
                    "is_active": True,
                    "supports_volume": True,
                    "volume_percent": 42,
                }
            ]
        }

    async def playlists(self, *, limit: int, offset: int):
        self.playlists_calls += 1
        items = [
            {
                "id": "playlist-b",
                "uri": "spotify:playlist:playlist-b",
                "name": "Beta",
                "owner": {"display_name": "Gabriel"},
                "tracks": {"total": 2},
            },
            {
                "id": "playlist-a",
                "uri": "spotify:playlist:playlist-a",
                "name": "Alpha",
                "owner": {"display_name": "Gabriel"},
                "tracks": {"total": 1},
            },
            {
                "id": "playlist-c",
                "uri": "spotify:playlist:playlist-c",
                "name": "charlie",
                "owner": {"display_name": "Gabriel"},
                "tracks": {"total": 3},
            },
        ]
        page_items = items[offset : offset + 2]
        next_url = "https://api.spotify.com/v1/me/playlists?offset=2" if offset + len(page_items) < len(items) else None
        return {"total": len(items), "limit": limit, "offset": offset, "next": next_url, "items": page_items}

    async def saved_tracks(self, *, limit: int, offset: int):
        self.saved_tracks_calls += 1
        return {"total": 5, "items": []}

    async def recently_played_tracks(self, *, limit: int):
        self.recent_tracks_calls += 1
        return {
            "items": [
                {
                    "track": {
                        "id": "recent-1",
                        "uri": "spotify:track:recent-1",
                        "name": "Recent One",
                        "artists": [{"name": "Artist"}],
                        "album": {"name": "Album", "images": []},
                        "duration_ms": 123000,
                    }
                }
            ][:limit]
        }


@pytest.mark.asyncio
async def test_refresh_and_publish_schedules_follow_up_refreshes(monkeypatch):
    client = FakeSpotifyClient()
    published: list[str | None] = []
    scheduled = []

    async def fake_publish_if_changed(state, *, force=False):
        published.append(state.title if state else None)
        published.append(f"force={force}")
        return True

    def fake_create_task(coro):
        scheduled.append(coro)
        coro.close()
        return None

    monkeypatch.setattr(runtime.broker, "publish_if_changed", fake_publish_if_changed)
    monkeypatch.setattr(knob_state.asyncio, "create_task", fake_create_task)

    did_publish = await knob_state.refresh_and_publish(client, follow_up_delays=(0.5, 1.5))

    assert published == ["Song 1", "force=False"]
    assert len(scheduled) == 2
    assert did_publish is True


@pytest.mark.asyncio
async def test_refresh_after_successful_command_forces_state_publish(monkeypatch):
    client = FakeSpotifyClient()
    calls = []

    async def fake_publish_if_changed(state, *, force=False):
        calls.append((state.title if state else None, force))
        return True

    monkeypatch.setattr(runtime.broker, "publish_if_changed", fake_publish_if_changed)

    did_publish = await knob_state.refresh_after_successful_command(client)

    assert calls == [("Song 1", True)]
    assert did_publish is True


@pytest.mark.asyncio
async def test_mqtt_knob_snapshot_publishes_control_state(monkeypatch):
    published = []
    status_forces = []
    scheduled_art = []

    async def fake_publish_mqtt_retained(topic, payload, *, force=False):
        published.append((topic, payload, force))

    async def fake_publish_mqtt_art_payloads(_client, _state, _options):
        return None

    async def fake_publish_mqtt_status(
        command_type=None,
        command_request_id=None,
        command_pending=None,
        command_ok=None,
        command_error=None,
        command_metadata=None,
        force_publish=False,
    ):
        _ = (command_type, command_request_id, command_pending, command_ok)
        status_forces.append(force_publish)
        return None

    async def fake_prewarm_cached_track_art(*_args):
        return None

    async def fake_resolved_context_name(*_args, **_kwargs):
        return "Resolved Playlist"

    def fake_schedule_mqtt_art_publish(_client, state, options):
        scheduled_art.append((state.item_id if state else None, options.size))

    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", fake_publish_mqtt_retained)
    monkeypatch.setattr(artwork, "publish_mqtt_art_payloads", fake_publish_mqtt_art_payloads)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)
    monkeypatch.setattr(artwork, "prewarm_cached_track_art", fake_prewarm_cached_track_art)
    monkeypatch.setattr(knob_state, "resolved_context_name", fake_resolved_context_name)
    monkeypatch.setattr(artwork, "schedule_mqtt_art_publish", fake_schedule_mqtt_art_publish)

    state = PlaybackSnapshot(
        is_playing=True,
        item_id="track-1",
        item_uri="spotify:track:track-1",
        title="Song",
        artists=["Artist"],
        device_id="device-1",
        device_name="Speaker",
        device_volume_percent=42,
        volume_control_supported=True,
        album="Album fallback",
        raw={"context": {"type": "playlist", "uri": "spotify:playlist:playlist-1"}},
    )

    await knob_state.mqtt_knob_snapshot(7, state, force_publish=True)

    control = [(payload, force) for topic, payload, force in published if topic == "control_state"]
    assert len(control) == 1
    payload, force = control[0]
    assert force is True
    assert status_forces == [True]
    assert payload["version"] == 7
    assert payload["playing"] is True
    assert payload["track_id"] == "track-1"
    assert payload["context"]["display_name"] == "Resolved Playlist"
    assert payload["device"]["id"] == "device-1"
    assert payload["device"]["volume_percent"] == 42
    assert scheduled_art == [("track-1", runtime.settings.mqtt_knob_art_size)]


@pytest.mark.asyncio
async def test_refresh_devices_and_publish_updates_cache_and_retained_topic(monkeypatch):
    client = FakeDevicesClient()
    published = []
    previous_cached = device_targets.cached_devices

    async def fake_publish_mqtt_retained(topic, payload):
        published.append((topic, payload))

    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", fake_publish_mqtt_retained)
    device_targets.cached_devices = None
    try:
        payload = await knob_state.refresh_devices_and_publish(client)
        cached = device_targets.cached_devices
    finally:
        device_targets.cached_devices = previous_cached

    assert client.devices_calls == 1
    assert cached is not None
    assert cached[0]["id"] == "device-1"
    assert payload["items"][0]["id"] == "device-1"
    assert published == [("devices", payload)]


@pytest.mark.asyncio
async def test_library_root_uses_cached_devices_without_fetching_devices():
    client = FakeDevicesClient()
    previous_cached = device_targets.cached_devices
    device_targets.cached_devices = [{"id": "cached-device"}]
    try:
        payload = await library_payloads.build_library_root_payload(client)
    finally:
        device_targets.cached_devices = previous_cached

    assert client.devices_calls == 0
    assert payload["pages"][2]["kind"] == "recent_tracks"
    assert payload["pages"][2]["total"] == 1
    assert payload["pages"][3]["total"] == 1


@pytest.mark.asyncio
async def test_mqtt_devices_request_publishes_advertised_devices_library_page(monkeypatch):
    client = FakeDevicesClient()
    published = []
    previous_cached = device_targets.cached_devices

    async def fake_publish_mqtt_retained(topic, payload):
        published.append((topic, payload))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(runtime.broker, "publish_mqtt_retained", fake_publish_mqtt_retained)
    device_targets.cached_devices = None
    try:
        result = await command_flow.handle_mqtt_request({"request_id": "devices-1", "type": "devices", "offset": 6, "limit": 6})
    finally:
        device_targets.cached_devices = previous_cached

    assert result["published_topic"] == runtime.broker.mqtt_topic("devices")
    assert [topic for topic, _payload in published] == ["devices", "library/page"]
    devices_payload = published[0][1]
    page_payload = published[1][1]
    assert devices_payload["request_id"] == "devices-1"
    assert devices_payload["offset"] == 6
    assert devices_payload["limit"] == 6
    assert page_payload["request_id"] == "devices-1"
    assert page_payload["kind"] == "devices"
    assert page_payload["page"] == 3
    assert page_payload["offset"] == 6
    assert page_payload["limit"] == 6


@pytest.mark.asyncio
async def test_mqtt_refresh_request_forces_observable_retained_state(monkeypatch):
    refreshes = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False, wait=False):
        refreshes.append((tuple(follow_up_delays), force_publish, wait))
        return True

    async def fake_publish_mqtt_status(*_args, **_kwargs):
        return None

    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    result = await command_flow.handle_mqtt_request({"request_id": "refresh-1", "type": "refresh"})

    assert refreshes == [((), True, True)]
    assert result == {"state_version": runtime.broker.version}


@pytest.mark.asyncio
async def test_recent_tracks_library_page_uses_recent_window():
    client = FakeDevicesClient()

    payload = await library_payloads.build_library_page_payload(
        client,
        request_id="recent-1",
        page=2,
        kind="recent_tracks",
        offset=0,
        limit=3,
    )

    assert payload["request_id"] == "recent-1"
    assert payload["kind"] == "recent_tracks"
    assert payload["title"] == "Recent"
    assert payload["items"][0]["uri"] == "spotify:track:recent-1"
    assert payload["items"][0]["item_kind"] == "track"


@pytest.mark.asyncio
async def test_full_playlists_payload_paginates_all_playlists_in_spotify_order(monkeypatch):
    client = FakeDevicesClient()
    previous_sort = runtime.settings.spotify_playlist_sort
    monkeypatch.setattr(runtime.settings, "spotify_playlist_sort", "spotify")

    payload = await library_payloads.build_full_playlists_payload(client)

    monkeypatch.setattr(runtime.settings, "spotify_playlist_sort", previous_sort)
    assert client.playlists_calls == 2
    assert payload["total"] == 3
    assert [item["title"] for item in payload["items"]] == ["Beta", "Alpha", "charlie"]
    assert payload["sort_order"] == "spotify"


@pytest.mark.asyncio
async def test_full_playlists_payload_can_sort_alphabetically(monkeypatch):
    client = FakeDevicesClient()
    previous_sort = runtime.settings.spotify_playlist_sort
    monkeypatch.setattr(runtime.settings, "spotify_playlist_sort", "alpha")

    payload = await library_payloads.build_full_playlists_payload(client)

    monkeypatch.setattr(runtime.settings, "spotify_playlist_sort", previous_sort)
    assert client.playlists_calls == 2
    assert [item["title"] for item in payload["items"]] == ["Alpha", "Beta", "charlie"]
    assert payload["sort_order"] == "alpha"


@pytest.mark.asyncio
async def test_full_playlists_payload_windows_after_global_sort(monkeypatch):
    client = FakeDevicesClient()
    previous_sort = runtime.settings.spotify_playlist_sort
    monkeypatch.setattr(runtime.settings, "spotify_playlist_sort", "alpha")

    payload = await library_payloads.build_full_playlists_payload(client, offset=1, limit=1)

    monkeypatch.setattr(runtime.settings, "spotify_playlist_sort", previous_sort)
    assert payload["offset"] == 1
    assert payload["limit"] == 1
    assert payload["total"] == 3
    assert payload["next_offset"] == 2
    assert payload["items"][0]["slot"] == 1
    assert payload["items"][0]["title"] == "Beta"


@pytest.mark.asyncio
async def test_mqtt_next_previous_do_not_use_implicit_target_device(monkeypatch):
    client = FakeCommandSpotifyClient()
    refreshes = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        refreshes.append(tuple(follow_up_delays))

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await command_flow.handle_mqtt_command({"request_id": "knob-next-1", "type": "next"})
    await command_flow.handle_mqtt_command({"request_id": "knob-prev-1", "type": "previous"})
    await command_flow.handle_mqtt_command({"type": "next", "device_id": "speaker-1"})

    assert client.calls == [
        ("next", None),
        ("previous", None),
        ("next", "speaker-1"),
    ]
    assert refreshes == [
        runtime.settings.command_followup_refresh_delays_for("next"),
        runtime.settings.command_followup_refresh_delays_for("previous"),
        runtime.settings.command_followup_refresh_delays_for("next"),
    ]
    assert status_pulses == [
        ("next", "knob-next-1", True, None),
        ("next", "knob-next-1", True, None),
        ("next", "knob-next-1", False, True),
        ("previous", "knob-prev-1", True, None),
        ("previous", "knob-prev-1", True, None),
        ("previous", "knob-prev-1", False, True),
        ("next", None, True, None),
        ("next", None, True, None),
        ("next", None, False, True),
    ]


@pytest.mark.asyncio
async def test_mqtt_transfer_refreshes_devices_and_state(monkeypatch):
    client = FakeCommandSpotifyClient()
    refreshes = []
    device_refreshes = []
    events = []
    status_pulses = []
    final_metadata = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        events.append(("refresh", tuple(follow_up_delays), force_publish))
        refreshes.append(tuple(follow_up_delays))
        return True

    async def fake_refresh_devices_and_publish(_client):
        events.append(("devices", _client))
        device_refreshes.append(True)
        return {"items": []}

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        events.append(("status", command_type, command_request_id, command_pending, command_ok))
        status_pulses.append((command_type, command_request_id, command_pending, command_ok))
        if command_metadata and command_metadata.get("device_refresh_ok") is not None:
            final_metadata.append(command_metadata)

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "refresh_devices_and_publish", fake_refresh_devices_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)
    monkeypatch.setattr(runtime.store, "set_target_device", lambda _target: None)

    result = await command_flow.handle_mqtt_command(
        {"request_id": "knob-transfer-1", "type": "transfer", "device_id": "speaker-1", "set_target": True}
    )

    assert client.calls == [("transfer", "speaker-1")]
    assert device_refreshes == [True]
    assert refreshes == [runtime.settings.command_followup_refresh_delays_for("transfer")]
    assert result["device_refresh_ok"] is True
    assert result["published_devices"] is True
    assert final_metadata[-1]["device_refresh_ok"] is True
    assert final_metadata[-1]["published_devices"] is True
    assert status_pulses == [
        ("transfer", "knob-transfer-1", True, None),
        ("transfer", "knob-transfer-1", True, None),
        ("transfer", "knob-transfer-1", False, True),
    ]
    assert events == [
        ("status", "transfer", "knob-transfer-1", True, None),
        ("status", "transfer", "knob-transfer-1", True, None),
        ("devices", client),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("transfer"), True),
        ("status", "transfer", "knob-transfer-1", False, True),
    ]


@pytest.mark.asyncio
async def test_mqtt_transfer_success_survives_device_refresh_failure(monkeypatch):
    client = FakeCommandSpotifyClient()
    status_pulses = []
    final_metadata = []
    previous_error = runtime.broker.last_spotify_error

    async def fake_refresh_devices_and_publish(_client):
        raise RuntimeError("devices unavailable")

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        return True

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok))
        if command_metadata and command_metadata.get("device_refresh_ok") is not None:
            final_metadata.append(command_metadata)

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_devices_and_publish", fake_refresh_devices_and_publish)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)
    monkeypatch.setattr(runtime.store, "set_target_device", lambda _target: None)

    try:
        result = await command_flow.handle_mqtt_command(
            {"request_id": "knob-transfer-device-refresh-fail", "type": "transfer", "device_id": "speaker-1", "set_target": True}
        )
        assert runtime.broker.last_spotify_error == "devices unavailable"
    finally:
        runtime.broker.last_spotify_error = previous_error

    assert result["published_state"] is True
    assert result["state_refresh_ok"] is True
    assert result["state_publish_forced"] is True
    assert result["device_refresh_ok"] is False
    assert result["published_devices"] is False
    assert final_metadata[-1]["device_refresh_ok"] is False
    assert final_metadata[-1]["published_devices"] is False
    assert client.calls == [("transfer", "speaker-1")]
    assert status_pulses == [
        ("transfer", "knob-transfer-device-refresh-fail", True, None),
        ("transfer", "knob-transfer-device-refresh-fail", True, None),
        ("transfer", "knob-transfer-device-refresh-fail", False, True),
    ]


@pytest.mark.asyncio
async def test_mqtt_command_status_stays_pending_until_state_refresh_confirms(monkeypatch):
    client = FakeCommandSpotifyClient()
    events = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        events.append(("refresh", tuple(follow_up_delays), force_publish))
        return True

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        events.append(("status", command_type, command_request_id, command_pending, command_ok, command_metadata))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await command_flow.handle_mqtt_command({"request_id": "knob-next-ack", "type": "next"})

    assert events[0] == ("status", "next", "knob-next-ack", True, None, {"phase": "pending"})
    assert events[1] == (
        "status",
        "next",
        "knob-next-ack",
        True,
        None,
        {"phase": "accepted", "playback_affecting": True, "expected_playing": True},
    )
    assert events[2] == ("refresh", runtime.settings.command_followup_refresh_delays_for("next"), True)
    assert events[3][0:5] == ("status", "next", "knob-next-ack", False, True)
    assert events[3][5]["phase"] == "confirmed"
    assert events[3][5]["state_confirmed"] is True
    assert events[3][5]["queue_status_source"] == QUEUE_STATUS_SOURCE


@pytest.mark.asyncio
async def test_mqtt_fast_controls_use_command_follow_up_profiles(monkeypatch):
    client = FakeCommandSpotifyClient()
    refreshes = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        refreshes.append((tuple(follow_up_delays), force_publish))
        return True

    async def fake_command_device_id(_client, device_id):
        return device_id

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        _ = command_error
        status_pulses.append((command_type, command_request_id, command_pending, command_ok))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(device_targets, "command_device_id", fake_command_device_id)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await command_flow.handle_mqtt_command(
        {"request_id": "knob-volume-1", "type": "volume_set", "volume_percent": 42, "device_id": "speaker-1"}
    )
    await command_flow.handle_mqtt_command(
        {"request_id": "knob-seek-1", "type": "seek", "position_ms": 30000, "device_id": "speaker-1"}
    )
    await command_flow.handle_mqtt_command(
        {"request_id": "knob-shuffle-1", "type": "shuffle_set", "enabled": True, "device_id": "speaker-1"}
    )
    await command_flow.handle_mqtt_command(
        {"request_id": "knob-repeat-1", "type": "repeat_set", "mode": "context", "device_id": "speaker-1"}
    )

    assert client.calls == [
        ("volume", "speaker-1"),
        ("seek", "speaker-1"),
        ("shuffle", "speaker-1"),
        ("repeat", "speaker-1"),
    ]
    assert refreshes == [
        (runtime.settings.command_followup_refresh_delays_for("volume_set"), True),
        (runtime.settings.command_followup_refresh_delays_for("seek"), True),
        (runtime.settings.command_followup_refresh_delays_for("shuffle_set"), True),
        (runtime.settings.command_followup_refresh_delays_for("repeat_set"), True),
    ]
    assert status_pulses == [
        ("volume_set", "knob-volume-1", True, None),
        ("volume_set", "knob-volume-1", True, None),
        ("volume_set", "knob-volume-1", False, True),
        ("seek", "knob-seek-1", True, None),
        ("seek", "knob-seek-1", True, None),
        ("seek", "knob-seek-1", False, True),
        ("shuffle_set", "knob-shuffle-1", True, None),
        ("shuffle_set", "knob-shuffle-1", True, None),
        ("shuffle_set", "knob-shuffle-1", False, True),
        ("repeat_set", "knob-repeat-1", True, None),
        ("repeat_set", "knob-repeat-1", True, None),
        ("repeat_set", "knob-repeat-1", False, True),
    ]


@pytest.mark.asyncio
async def test_mqtt_ignored_volume_command_reports_explicit_result(monkeypatch):
    client = FakeCommandSpotifyClient()
    status_pulses = []
    previous_state = runtime.broker.current_state

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        _ = command_error
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_metadata))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)
    runtime.broker.current_state = PlaybackSnapshot(volume_control_supported=False)
    try:
        result = await command_flow.handle_mqtt_command(
            {"request_id": "knob-volume-ignored", "type": "volume_set", "volume_percent": 42}
        )
    finally:
        runtime.broker.current_state = previous_state

    assert client.calls == []
    assert result["ok"] is False
    assert result["phase"] == "failed"
    assert result["ignored"] is True
    assert result["reason"] == "volume_control_unsupported"
    assert result["state_confirmed"] is False
    assert status_pulses == [
        ("volume_set", "knob-volume-ignored", True, None, {"phase": "pending"}),
        ("volume_set", "knob-volume-ignored", False, False, result),
    ]


@pytest.mark.asyncio
async def test_mqtt_command_success_survives_refresh_failure(monkeypatch):
    client = FakeCommandSpotifyClient()
    status_pulses = []
    previous_error = runtime.broker.last_spotify_error

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        raise RuntimeError("refresh unavailable")

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    try:
        result = await command_flow.handle_mqtt_command({"request_id": "knob-next-refresh-fail", "type": "next"})
        assert runtime.broker.last_spotify_error == "refresh unavailable"
    finally:
        runtime.broker.last_spotify_error = previous_error

    assert result["published_state"] is False
    assert result["state_refresh_ok"] is False
    assert result["state_publish_forced"] is True
    assert result["playback_affecting"] is True
    assert status_pulses == [
        ("next", "knob-next-refresh-fail", True, None),
        ("next", "knob-next-refresh-fail", True, None),
        ("next", "knob-next-refresh-fail", False, False),
    ]


@pytest.mark.asyncio
async def test_mqtt_save_track_uses_payload_track_uri_and_publishes_status(monkeypatch):
    client = FakeCommandSpotifyClient()
    refreshes = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        refreshes.append(tuple(follow_up_delays))

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_metadata))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await command_flow.handle_mqtt_command(
        {
            "request_id": "knob-like-1",
            "type": "save_current_track",
            "track_uri": "spotify:track:track-1",
        }
    )

    assert client.calls == [("save_track", "track-1")]
    assert refreshes == [runtime.settings.command_followup_refresh_delays_for("save_current_track")]
    assert status_pulses[0] == ("save_current_track", "knob-like-1", True, None, {"phase": "pending"})
    assert status_pulses[1] == (
        "save_current_track",
        "knob-like-1",
        True,
        None,
        {"phase": "accepted", "playback_affecting": False},
    )
    assert status_pulses[2][0:4] == ("save_current_track", "knob-like-1", False, True)
    assert status_pulses[2][4]["phase"] == "confirmed"
    assert status_pulses[2][4]["track_saved"] is True


@pytest.mark.asyncio
async def test_mqtt_unsave_track_falls_back_to_current_state(monkeypatch):
    client = FakeCommandSpotifyClient()
    refreshes = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        refreshes.append(tuple(follow_up_delays))

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_metadata))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    runtime.broker.current_state = PlaybackSnapshot(item_id="track-2")
    try:
        await command_flow.handle_mqtt_command({"request_id": "knob-unlike-1", "type": "unsave_current_track"})
    finally:
        runtime.broker.current_state = None

    assert client.calls == [("remove_saved_track", "track-2")]
    assert refreshes == [runtime.settings.command_followup_refresh_delays_for("unsave_current_track")]
    assert status_pulses[0] == ("unsave_current_track", "knob-unlike-1", True, None, {"phase": "pending"})
    assert status_pulses[1] == (
        "unsave_current_track",
        "knob-unlike-1",
        True,
        None,
        {"phase": "accepted", "playback_affecting": False},
    )
    assert status_pulses[2][0:4] == ("unsave_current_track", "knob-unlike-1", False, True)
    assert status_pulses[2][4]["phase"] == "confirmed"
    assert status_pulses[2][4]["track_saved"] is False


@pytest.mark.asyncio
async def test_mqtt_play_pause_does_not_use_implicit_target_device(monkeypatch):
    client = FakeCommandSpotifyClient()
    refreshes = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        refreshes.append((tuple(follow_up_delays), force_publish))
        return True

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        _ = command_error
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_metadata))
        return None

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    runtime.broker.current_state = PlaybackSnapshot(is_playing=True)
    try:
        await command_flow.handle_mqtt_command({"type": "play_pause"})
        runtime.broker.current_state = PlaybackSnapshot(is_playing=False)
        await command_flow.handle_mqtt_command({"type": "play_pause"})
        await command_flow.handle_mqtt_command({"request_id": "knob-play-1", "type": "play", "device_id": "speaker-1"})
        await command_flow.handle_mqtt_command({"type": "pause", "device_id": "speaker-1"})
    finally:
        runtime.broker.current_state = None

    assert client.calls == [
        ("pause", None),
        ("play", None),
        ("play", "speaker-1"),
        ("pause", "speaker-1"),
    ]
    assert refreshes == [
        (runtime.settings.command_followup_refresh_delays_for("play_pause"), True),
        (runtime.settings.command_followup_refresh_delays_for("play_pause"), True),
        (runtime.settings.command_followup_refresh_delays_for("play"), True),
        (runtime.settings.command_followup_refresh_delays_for("pause"), True),
    ]
    assert len(status_pulses) == 12
    for index in range(0, len(status_pulses), 3):
        pending, accepted, confirmed = status_pulses[index : index + 3]
        assert pending[2:4] == (True, None)
        assert pending[4] == {"phase": "pending"}
        assert accepted[2:4] == (True, None)
        assert accepted[4]["phase"] == "accepted"
        assert confirmed[2:4] == (False, True)
        assert confirmed[4]["phase"] == "confirmed"
        assert confirmed[4]["state_confirmed"] is True


@pytest.mark.asyncio
async def test_rest_controls_use_command_specific_follow_up_profiles(monkeypatch):
    client = FakeCommandSpotifyClient()
    events = []
    refreshes = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        events.append(("refresh", tuple(follow_up_delays)))
        refreshes.append(tuple(follow_up_delays))
        return True

    async def fake_command_device_id(_client, device_id):
        return device_id

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        _ = (command_pending, command_ok)
        events.append(("status", command_type, command_request_id, command_metadata))
        status_pulses.append((command_type, command_request_id, command_metadata))

    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(device_targets, "command_device_id", fake_command_device_id)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await routes_playback.play(PlaybackCommand(device_id="speaker-1"), client=client)
    await routes_playback.pause(device_id="speaker-2", client=client)
    await routes_playback.next_track(client=client)
    await routes_playback.previous_track(client=client)

    assert client.calls == [
        ("play", "speaker-1"),
        ("pause", "speaker-2"),
        ("next", None),
        ("previous", None),
    ]
    assert refreshes == [
        runtime.settings.command_followup_refresh_delays_for("play"),
        runtime.settings.command_followup_refresh_delays_for("pause"),
        runtime.settings.command_followup_refresh_delays_for("next"),
        runtime.settings.command_followup_refresh_delays_for("previous"),
    ]
    expected_metadata = {
        "state_version": runtime.broker.version,
        "published_state": True,
        "state_refresh_ok": True,
        "state_publish_forced": True,
        "playback_affecting": True,
        "queue_status_published": True,
        "queue_status_source": QUEUE_STATUS_SOURCE,
    }
    expected_playing_metadata = {**expected_metadata, "expected_playing": True}
    expected_paused_metadata = {**expected_metadata, "expected_playing": False}
    assert status_pulses == [
        ("play", None, None),
        ("play", None, expected_playing_metadata),
        ("pause", None, None),
        ("pause", None, expected_paused_metadata),
        ("next", None, None),
        ("next", None, expected_playing_metadata),
        ("previous", None, None),
        ("previous", None, expected_playing_metadata),
    ]
    assert events == [
        ("status", "play", None, None),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("play")),
        ("status", "play", None, expected_playing_metadata),
        ("status", "pause", None, None),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("pause")),
        ("status", "pause", None, expected_paused_metadata),
        ("status", "next", None, None),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("next")),
        ("status", "next", None, expected_playing_metadata),
        ("status", "previous", None, None),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("previous")),
        ("status", "previous", None, expected_playing_metadata),
    ]


@pytest.mark.asyncio
async def test_rest_seek_and_volume_publish_status_before_refresh(monkeypatch):
    client = FakeCommandSpotifyClient()
    events = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        events.append(("refresh", tuple(follow_up_delays)))

    async def fake_command_device_id(_client, device_id):
        return device_id

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        _ = (command_request_id, command_pending)
        events.append(("status", command_type, command_ok, command_metadata))

    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(device_targets, "command_device_id", fake_command_device_id)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await routes_playback.seek(SeekCommand(position_ms=42000, device_id="speaker-1"), client=client)
    await routes_playback.set_volume(VolumeCommand(volume_percent=42, device_id="speaker-2"), client=client)

    expected_seek_metadata = {
        "state_version": runtime.broker.version,
        "published_state": None,
        "state_refresh_ok": None,
        "state_publish_forced": True,
        "playback_affecting": True,
        "queue_status_published": None,
        "queue_status_source": QUEUE_STATUS_SOURCE,
    }
    expected_volume_metadata = {
        "state_version": runtime.broker.version,
        "published_state": None,
        "state_refresh_ok": None,
        "state_publish_forced": True,
        "playback_affecting": False,
    }
    assert client.calls == [("seek", "speaker-1"), ("volume", "speaker-2")]
    assert events == [
        ("status", "seek", True, None),
        ("refresh", ()),
        ("status", "seek", True, expected_seek_metadata),
        ("status", "volume_set", True, None),
        ("refresh", ()),
        ("status", "volume_set", True, expected_volume_metadata),
    ]


@pytest.mark.asyncio
async def test_rest_control_success_survives_refresh_failure(monkeypatch):
    client = FakeCommandSpotifyClient()
    status_pulses = []
    previous_error = runtime.broker.last_spotify_error

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        raise RuntimeError("rest refresh unavailable")

    async def fake_command_device_id(_client, device_id):
        return device_id

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok))

    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(device_targets, "command_device_id", fake_command_device_id)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    try:
        await routes_playback.play(PlaybackCommand(device_id="speaker-1"), client=client)
        assert runtime.broker.last_spotify_error == "rest refresh unavailable"
    finally:
        runtime.broker.last_spotify_error = previous_error

    assert client.calls == [("play", "speaker-1")]
    assert status_pulses == [
        ("play", None, None, True),
        ("play", None, None, True),
    ]


@pytest.mark.asyncio
async def test_rest_transfer_paths_use_transfer_follow_up_profile(monkeypatch):
    client = FakeCommandSpotifyClient()
    events = []
    refreshes = []
    device_refreshes = []
    targets = []
    status_pulses = []

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        events.append(("refresh", tuple(follow_up_delays)))
        refreshes.append(tuple(follow_up_delays))
        return True

    async def fake_refresh_devices_and_publish(_client):
        events.append(("devices", _client))
        device_refreshes.append(_client)
        return {"items": []}

    async def fake_resolve_target_device_id(*_args, **_kwargs):
        return "speaker-1"

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        _ = (command_pending, command_ok)
        events.append(("status", command_type, command_request_id, command_metadata))
        status_pulses.append((command_type, command_request_id, command_metadata))

    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(knob_state, "refresh_devices_and_publish", fake_refresh_devices_and_publish)
    monkeypatch.setattr(client, "spotify_configured", True, raising=False)
    monkeypatch.setattr(client, "resolve_target_device_id", fake_resolve_target_device_id, raising=False)
    monkeypatch.setattr(runtime.store, "set_target_device", lambda target: (targets.append(target), events.append(("target", target))))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    await routes_playback.set_target(
        TargetDeviceCommand(device_id="speaker-1", transfer_playback=True),
        client=client,
        state_store=runtime.store,
    )
    await routes_playback.transfer_playback(TransferPlaybackCommand(device_id="speaker-2"), client=client)

    assert client.calls == [
        ("transfer", "speaker-1"),
        ("transfer", "speaker-2"),
    ]
    assert refreshes == [
        runtime.settings.command_followup_refresh_delays_for("transfer"),
        runtime.settings.command_followup_refresh_delays_for("transfer"),
    ]
    assert device_refreshes == [client, client]
    assert status_pulses == [
        ("transfer", None, None),
        (
            "transfer",
            None,
            {
                "state_version": runtime.broker.version,
                "published_state": True,
                "state_refresh_ok": True,
                "state_publish_forced": True,
                "playback_affecting": True,
                "expected_playing": True,
                "queue_status_published": True,
                "queue_status_source": QUEUE_STATUS_SOURCE,
                "device_refresh_ok": True,
                "published_devices": True,
            },
        ),
        ("transfer", None, None),
        (
            "transfer",
            None,
            {
                "state_version": runtime.broker.version,
                "published_state": True,
                "state_refresh_ok": True,
                "state_publish_forced": True,
                "playback_affecting": True,
                "expected_playing": True,
                "queue_status_published": True,
                "queue_status_source": QUEUE_STATUS_SOURCE,
                "device_refresh_ok": True,
                "published_devices": True,
            },
        ),
    ]
    assert events == [
        ("target", TargetDevice(device_id="speaker-1", device_name=None)),
        ("status", "transfer", None, None),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("transfer")),
        ("devices", client),
        (
            "status",
            "transfer",
            None,
            {
                "state_version": runtime.broker.version,
                "published_state": True,
                "state_refresh_ok": True,
                "state_publish_forced": True,
                "playback_affecting": True,
                "expected_playing": True,
                "queue_status_published": True,
                "queue_status_source": QUEUE_STATUS_SOURCE,
                "device_refresh_ok": True,
                "published_devices": True,
            },
        ),
        ("target", TargetDevice(device_id="speaker-2", device_name=None)),
        ("status", "transfer", None, None),
        ("refresh", runtime.settings.command_followup_refresh_delays_for("transfer")),
        ("devices", client),
        (
            "status",
            "transfer",
            None,
            {
                "state_version": runtime.broker.version,
                "published_state": True,
                "state_refresh_ok": True,
                "state_publish_forced": True,
                "playback_affecting": True,
                "expected_playing": True,
                "queue_status_published": True,
                "queue_status_source": QUEUE_STATUS_SOURCE,
                "device_refresh_ok": True,
                "published_devices": True,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_rest_transfer_success_survives_device_refresh_failure(monkeypatch):
    client = FakeCommandSpotifyClient()
    status_pulses = []
    previous_error = runtime.broker.last_spotify_error
    targets = []

    async def fake_refresh_devices_and_publish(_client):
        raise RuntimeError("rest devices unavailable")

    async def fake_refresh_and_publish(_client, *, follow_up_delays=(), force_publish=False):
        return True

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_metadata))

    monkeypatch.setattr(knob_state, "refresh_devices_and_publish", fake_refresh_devices_and_publish)
    monkeypatch.setattr(knob_state, "refresh_and_publish", fake_refresh_and_publish)
    monkeypatch.setattr(runtime.store, "set_target_device", lambda target: targets.append(target))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    try:
        await routes_playback.transfer_playback(TransferPlaybackCommand(device_id="speaker-1"), client=client)
        assert runtime.broker.last_spotify_error == "rest devices unavailable"
    finally:
        runtime.broker.last_spotify_error = previous_error

    assert client.calls == [("transfer", "speaker-1")]
    assert [target.device_id for target in targets] == ["speaker-1"]
    assert status_pulses == [
        ("transfer", None, None, True, None),
        (
            "transfer",
            None,
            None,
            True,
            {
                "state_version": runtime.broker.version,
                "published_state": True,
                "state_refresh_ok": True,
                "state_publish_forced": True,
                "playback_affecting": True,
                "expected_playing": True,
                "queue_status_published": True,
                "queue_status_source": QUEUE_STATUS_SOURCE,
                "device_refresh_ok": False,
                "published_devices": False,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_rest_set_target_refreshes_devices_before_status(monkeypatch):
    client = FakeCommandSpotifyClient()
    events = []

    async def fake_refresh_devices_and_publish(_client):
        events.append(("devices", _client))
        return {"items": []}

    async def fake_publish_mqtt_status(
        command_type=None,
        command_request_id=None,
        command_pending=None,
        command_ok=None,
        command_error=None,
        command_metadata=None,
        force_publish=False,
    ):
        _ = (command_request_id, command_pending)
        events.append(("status", command_type, force_publish, command_metadata))

    monkeypatch.setattr(client, "spotify_configured", True, raising=False)
    monkeypatch.setattr(knob_state, "refresh_devices_and_publish", fake_refresh_devices_and_publish)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)
    monkeypatch.setattr(runtime.store, "set_target_device", lambda target: events.append(("target", target)))

    response = await routes_playback.set_target(
        TargetDeviceCommand(device_id="speaker-1"),
        client=client,
        state_store=runtime.store,
    )

    assert response["resolved_device_id"] == "speaker-1"
    assert events == [
        ("target", TargetDevice(device_id="speaker-1", device_name=None)),
        ("devices", client),
        (
            "status",
            "set_target",
            True,
            {"device_refresh_ok": True, "published_devices": True},
        ),
    ]


@pytest.mark.asyncio
async def test_target_device_readiness_reports_risks():
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": False},
        {"id": "restricted-1", "name": "Restricted", "is_restricted": True, "supports_volume": True},
    ]

    readiness = await device_targets.target_device_readiness(
        client,
        TargetDevice(device_id="speaker-1"),
        refresh=True,
    )
    restricted = await device_targets.target_device_readiness(
        client,
        TargetDevice(device_id="restricted-1"),
        refresh=True,
    )
    missing = await device_targets.target_device_readiness(
        client,
        TargetDevice(device_id="missing"),
        refresh=True,
    )

    assert readiness["safe_for_live_control"] is True
    assert readiness["ready_for_live_control"] is False
    assert readiness["active"] is False
    assert readiness["volume_control_supported"] is False
    assert readiness["muted_or_zero_volume"] is False
    assert readiness["resolved_device_id"] == "speaker-1"
    assert readiness["risks"] == ["inactive_device", "volume_unavailable"]
    assert restricted["safe_for_live_control"] is False
    assert restricted["ready_for_live_control"] is False
    assert "restricted_device" in restricted["risks"]
    assert missing["safe_for_live_control"] is False
    assert missing["ready_for_live_control"] is False
    assert "target_not_found" in missing["risks"]


def test_cached_target_readiness_reports_unavailable_without_device_cache(monkeypatch):
    previous_cached = device_targets.cached_devices
    device_targets.cached_devices = None
    try:
        readiness = device_targets.cached_target_readiness(TargetDevice(device_id="speaker-1"))
    finally:
        device_targets.cached_devices = previous_cached

    assert readiness["source"] == "unavailable"
    assert readiness["safe_for_live_control"] is False
    assert readiness["ready_for_live_control"] is False
    assert readiness["last_update_at"] == readiness["checked_at"]
    assert readiness["risks"] == ["devices_not_cached"]


def test_mqtt_status_payload_uses_cached_target_readiness(monkeypatch):
    previous_cached = device_targets.cached_devices
    previous_target = runtime.store.get_target_device()
    device_targets.cached_devices = [{"id": "speaker-1", "name": "Speaker 1", "is_active": True, "supports_volume": True}]
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-1"))
    try:
        payload = knob_state.mqtt_status_payload()
    finally:
        device_targets.cached_devices = previous_cached
        monkeypatch.setattr(runtime.store, "get_target_device", lambda: previous_target)

    assert payload["target_readiness"]["safe_for_live_control"] is True
    assert payload["target_readiness"]["ready_for_live_control"] is True
    assert payload["target_readiness"]["active"] is True
    assert payload["target_readiness"]["volume_control_supported"] is True
    assert payload["target_readiness"]["last_update_at"] == payload["target_readiness"]["checked_at"]
    assert payload["target_readiness"]["resolved_device_id"] == "speaker-1"
    assert payload["target_readiness"]["risks"] == []
    assert payload["direct_spotify"]["transport"] == "spotify_web_api"
    assert payload["direct_spotify"]["credential_owner"] == "local_bridge"
    assert payload["direct_spotify"]["token_secret_exposed"] is False
    assert payload["direct_spotify"]["missing_required_scopes"] == []
    assert payload["direct_spotify"]["scope_issue"] is None
    assert "refresh_token" not in payload["direct_spotify"]


def test_mqtt_status_payload_surfaces_library_write_scope_recovery():
    previous_result = runtime.broker.last_mqtt_command_result
    runtime.broker.last_mqtt_command_result = {
        "ok": False,
        "command": "unsave_current_track",
        "request_id": "unlike-1",
        "error": "Client error '403 Forbidden' for url 'https://api.spotify.com/v1/me/tracks?ids=track-1'",
        "error_envelope": {
            "type": "HTTPStatusError",
            "message": "Client error '403 Forbidden' for url 'https://api.spotify.com/v1/me/tracks?ids=track-1'",
            "source": "mqtt_command",
        },
    }
    try:
        payload = knob_state.mqtt_status_payload()
    finally:
        runtime.broker.last_mqtt_command_result = previous_result

    direct = payload["direct_spotify"]
    assert direct["missing_required_scopes"] == ["user-library-modify"]
    assert direct["scope_issue"]["code"] == "spotify_library_write_forbidden"
    assert direct["scope_issue"]["recovery_action"] == "Open /v1/auth/login and grant library access again."


def test_mqtt_status_payload_uses_active_playback_when_configured_target_is_stale(monkeypatch):
    previous_cached = device_targets.cached_devices
    previous_target = runtime.store.get_target_device()
    previous_state = runtime.broker.current_state
    previous_spotify = runtime.spotify
    device_targets.cached_devices = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": True, "supports_volume": True, "volume_percent": 40},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": True, "volume_percent": 40},
    ]
    runtime.broker.current_state = PlaybackSnapshot(is_playing=True, device_id="speaker-1")
    monkeypatch.setattr(runtime, "spotify", FakeCommandSpotifyClient())
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    try:
        payload = knob_state.mqtt_status_payload()
    finally:
        device_targets.cached_devices = previous_cached
        runtime.broker.current_state = previous_state
        monkeypatch.setattr(runtime, "spotify", previous_spotify)
        monkeypatch.setattr(runtime.store, "get_target_device", lambda: previous_target)

    assert payload["status"] == "ready"
    assert payload["target"]["device_id"] == "speaker-1"
    assert payload["target"]["resolved"] is True
    assert payload["target_readiness"]["source"] == "active_playback_fallback"
    assert payload["target_readiness"]["configured_target"] == {"device_id": "speaker-2", "device_name": None}
    assert payload["target_readiness"]["resolved_device_id"] == "speaker-1"
    assert payload["target_readiness"]["ready_for_live_control"] is True
    assert payload["target_readiness"]["playback_ready_for_live_control"] is True


def test_mqtt_status_payload_keeps_active_playback_ready_without_volume_support(monkeypatch):
    previous_cached = device_targets.cached_devices
    previous_target = runtime.store.get_target_device()
    previous_state = runtime.broker.current_state
    previous_spotify = runtime.spotify
    device_targets.cached_devices = [
        {"id": "phone-1", "name": "Phone", "is_active": True, "supports_volume": False, "volume_percent": None},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": True, "volume_percent": 40},
    ]
    runtime.broker.current_state = PlaybackSnapshot(is_playing=True, device_id="phone-1")
    monkeypatch.setattr(runtime, "spotify", FakeCommandSpotifyClient())
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    try:
        payload = knob_state.mqtt_status_payload()
    finally:
        device_targets.cached_devices = previous_cached
        runtime.broker.current_state = previous_state
        monkeypatch.setattr(runtime, "spotify", previous_spotify)
        monkeypatch.setattr(runtime.store, "get_target_device", lambda: previous_target)

    assert payload["status"] == "ready"
    assert payload["target"]["device_id"] == "phone-1"
    assert payload["runtime"]["target_ready"] is True
    assert payload["runtime"]["target_playback_ready"] is True
    assert payload["target_readiness"]["source"] == "active_playback_fallback"
    assert payload["target_readiness"]["ready_for_live_control"] is False
    assert payload["target_readiness"]["playback_ready_for_live_control"] is True
    assert payload["target_readiness"]["volume_control_supported"] is False
    assert payload["target_readiness"]["risks"] == ["volume_unavailable"]


def test_target_device_readiness_reports_zero_volume_risk():
    readiness = device_targets.target_device_readiness_from_devices(
        TargetDevice(device_id="speaker-1"),
        [{"id": "speaker-1", "name": "Speaker 1", "is_active": True, "supports_volume": True, "volume_percent": 0}],
        checked_at="2026-07-14T00:00:00+00:00",
    )

    assert readiness["safe_for_live_control"] is True
    assert readiness["ready_for_live_control"] is False
    assert readiness["muted_or_zero_volume"] is True
    assert readiness["risks"] == ["zero_volume"]


@pytest.mark.asyncio
async def test_verify_target_for_live_control_accepts_ready_target():
    client = FakeCommandSpotifyClient()
    target = TargetDevice(device_id="speaker-1")

    class Store:
        def get_target_device(self):
            return target

    response = await routes_playback.verify_target_for_live_control(client=client, state_store=Store())

    assert response["ok"] is True
    assert response["resolved_device_id"] == "speaker-1"
    assert response["readiness"]["ready_for_live_control"] is True
    assert response["readiness"]["risks"] == []


@pytest.mark.asyncio
async def test_verify_target_for_live_control_refuses_unready_target():
    client = FakeCommandSpotifyClient()
    target = TargetDevice(device_id="speaker-2")

    class Store:
        def get_target_device(self):
            return target

    with pytest.raises(HTTPException) as exc:
        await routes_playback.verify_target_for_live_control(client=client, state_store=Store())

    assert exc.value.status_code == 409
    assert exc.value.detail["readiness"]["safe_for_live_control"] is True
    assert exc.value.detail["readiness"]["ready_for_live_control"] is False
    assert exc.value.detail["readiness"]["risks"] == ["inactive_device", "volume_unavailable"]


@pytest.mark.asyncio
async def test_verify_target_for_live_control_requires_configured_target():
    client = FakeCommandSpotifyClient()

    class Store:
        def get_target_device(self):
            return None

    with pytest.raises(HTTPException) as exc:
        await routes_playback.verify_target_for_live_control(client=client, state_store=Store())

    assert exc.value.status_code == 409
    assert exc.value.detail["readiness"]["risks"] == ["target_not_configured"]


@pytest.mark.asyncio
async def test_rest_play_refuses_configured_target_that_is_not_ready(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": True},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": False},
    ]
    status_pulses = []

    async def fake_publish_mqtt_status(
        command_type=None,
        command_request_id=None,
        command_pending=None,
        command_ok=None,
        command_error=None,
        command_metadata=None,
        force_publish=False,
    ):
        status_pulses.append((command_type, command_ok, command_error, force_publish))

    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    with pytest.raises(HTTPException) as exc:
        await routes_playback.play(PlaybackCommand(), client=client)

    assert exc.value.status_code == 409
    assert exc.value.detail["readiness"]["ready_for_live_control"] is False
    assert exc.value.detail["readiness"]["risks"] == ["inactive_device", "volume_unavailable"]
    assert client.calls == []
    assert status_pulses == [
        ("play", False, "play target is not ready for live control: inactive_device,volume_unavailable", True)
    ]


@pytest.mark.asyncio
async def test_rest_seek_refuses_configured_target_that_is_not_ready(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": True},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": False},
    ]

    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))

    with pytest.raises(HTTPException) as exc:
        await routes_playback.seek(SeekCommand(position_ms=42000), client=client)

    assert exc.value.status_code == 409
    assert exc.value.detail["readiness"]["ready_for_live_control"] is False
    assert exc.value.detail["readiness"]["risks"] == ["inactive_device", "volume_unavailable"]
    assert client.calls == []


@pytest.mark.asyncio
async def test_rest_transfer_refuses_unsafe_target(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [{"id": "restricted-1", "name": "Restricted", "is_restricted": True}]
    monkeypatch.setattr(runtime.store, "set_target_device", lambda _target: None)

    with pytest.raises(HTTPException) as exc:
        await routes_playback.transfer_playback(TransferPlaybackCommand(device_id="restricted-1"), client=client)

    assert exc.value.status_code == 409
    assert exc.value.detail["readiness"]["risks"] == ["restricted_device", "inactive_device", "volume_unavailable"]
    assert client.calls == []


@pytest.mark.asyncio
async def test_mqtt_transfer_refuses_unsafe_target(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = []
    status_pulses = []

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_error))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    with pytest.raises(ValueError, match="not safe for live control"):
        await command_flow.handle_mqtt_command({"request_id": "knob-transfer-fail", "type": "transfer", "device_id": "missing"})

    assert client.calls == []
    assert status_pulses == [
        ("transfer", "knob-transfer-fail", True, None, None),
        (
            "transfer",
            "knob-transfer-fail",
            False,
            False,
            "transfer target is not safe for live control: target_not_found,missing_device_id",
        ),
    ]


@pytest.mark.asyncio
async def test_mqtt_next_refuses_configured_target_that_is_not_ready(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": True},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": False},
    ]
    status_pulses = []

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_error))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    with pytest.raises(device_targets.TargetNotReadyForLiveControl):
        await command_flow.handle_mqtt_command({"request_id": "knob-next-unready", "type": "next"})

    assert client.calls == []
    assert status_pulses == [
        ("next", "knob-next-unready", True, None, None),
        (
            "next",
            "knob-next-unready",
            False,
            False,
            "next target is not ready for live control: inactive_device,volume_unavailable",
        ),
    ]


@pytest.mark.asyncio
async def test_mqtt_next_uses_active_playback_when_configured_target_is_only_inactive(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": True, "supports_volume": True, "volume_percent": 40},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": True, "volume_percent": 40},
    ]
    refreshes = []
    status_pulses = []
    stored_targets = []

    async def fake_refresh_after_successful_command(_client, *, follow_up_delays=()):
        refreshes.append(tuple(follow_up_delays))
        return True

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_error, command_metadata))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    monkeypatch.setattr(runtime.store, "set_target_device", lambda target: stored_targets.append(target))
    monkeypatch.setattr(knob_state, "refresh_after_successful_command", fake_refresh_after_successful_command)
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    result = await command_flow.handle_mqtt_command({"request_id": "knob-next-fallback", "type": "next"})

    assert client.calls == [("next", "speaker-1")]
    assert stored_targets == [TargetDevice(device_id="speaker-1", device_name="Speaker 1")]
    assert refreshes == [runtime.settings.command_followup_refresh_delays_for("next")]
    assert result["published_state"] is True
    assert result["queue_status_published"] is True
    assert status_pulses[0] == ("next", "knob-next-fallback", True, None, None, {"phase": "pending"})
    assert status_pulses[1] == (
        "next",
        "knob-next-fallback",
        True,
        None,
        None,
        {"phase": "accepted", "playback_affecting": True, "expected_playing": True},
    )
    assert status_pulses[-1][3] is True
    assert status_pulses[-1][5]["queue_status_published"] is True


@pytest.mark.asyncio
async def test_mqtt_next_uses_active_playback_without_volume_support(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "phone-1", "name": "Phone", "is_active": True, "supports_volume": False, "volume_percent": None},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": True, "volume_percent": 40},
    ]
    refreshes = []
    stored_targets = []

    async def fake_refresh_after_successful_command(_client, *, follow_up_delays=()):
        refreshes.append(tuple(follow_up_delays))
        return True

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    monkeypatch.setattr(runtime.store, "set_target_device", lambda target: stored_targets.append(target))
    monkeypatch.setattr(knob_state, "refresh_after_successful_command", fake_refresh_after_successful_command)

    result = await command_flow.handle_mqtt_command({"request_id": "knob-next-phone", "type": "next"})

    assert client.calls == [("next", "phone-1")]
    assert stored_targets == [TargetDevice(device_id="phone-1", device_name="Phone")]
    assert refreshes == [runtime.settings.command_followup_refresh_delays_for("next")]
    assert result["published_state"] is True
    assert result["queue_status_published"] is True


@pytest.mark.asyncio
async def test_mqtt_seek_refuses_configured_target_that_is_not_ready(monkeypatch):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": True},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": False},
    ]
    status_pulses = []

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_error))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    with pytest.raises(device_targets.TargetNotReadyForLiveControl):
        await command_flow.handle_mqtt_command({"request_id": "knob-seek-unready", "type": "seek", "position_ms": 42000})

    assert client.calls == []
    assert status_pulses == [
        ("seek", "knob-seek-unready", True, None, None),
        (
            "seek",
            "knob-seek-unready",
            False,
            False,
            "seek target is not ready for live control: inactive_device,volume_unavailable",
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_type", "payload"),
    [
        ("shuffle_set", {"enabled": True}),
        ("repeat_set", {"mode": "context"}),
    ],
)
async def test_mqtt_playback_mode_commands_refuse_configured_target_that_is_not_ready(
    monkeypatch,
    command_type,
    payload,
):
    client = FakeCommandSpotifyClient()
    client.device_items = [
        {"id": "speaker-1", "name": "Speaker 1", "is_active": False, "supports_volume": True},
        {"id": "speaker-2", "name": "Speaker 2", "is_active": False, "supports_volume": False},
    ]
    status_pulses = []

    async def fake_publish_mqtt_status(command_type=None, command_request_id=None, command_pending=None, command_ok=None, command_error=None, command_metadata=None):
        status_pulses.append((command_type, command_request_id, command_pending, command_ok, command_error))

    monkeypatch.setattr(runtime, "spotify", client)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker-2"))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    command = {"request_id": f"knob-{command_type}-unready", "type": command_type, **payload}
    with pytest.raises(device_targets.TargetNotReadyForLiveControl):
        await command_flow.handle_mqtt_command(command)

    assert client.calls == []
    assert status_pulses == [
        (command_type, f"knob-{command_type}-unready", True, None, None),
        (
            command_type,
            f"knob-{command_type}-unready",
            False,
            False,
            f"{command_type} target is not ready for live control: inactive_device,volume_unavailable",
        ),
    ]


@pytest.mark.asyncio
async def test_rest_target_changes_publish_status_pulse(monkeypatch):
    status_pulses = []
    targets = []

    async def fake_publish_mqtt_status(
        command_type=None,
        command_request_id=None,
        command_pending=None,
        command_ok=None,
        command_error=None,
        command_metadata=None,
        force_publish=False,
    ):
        _ = command_pending
        status_pulses.append((command_type, command_request_id, command_ok, force_publish))

    monkeypatch.setattr(runtime.store, "set_target_device", lambda target: targets.append(target))
    monkeypatch.setattr(knob_state, "publish_mqtt_status", fake_publish_mqtt_status)

    client = FakeCommandSpotifyClient()
    monkeypatch.setattr(client, "spotify_configured", False, raising=False)

    await routes_playback.set_target(TargetDeviceCommand(device_id="speaker-1"), client=client, state_store=runtime.store)
    await routes_playback.set_target(TargetDeviceCommand(), client=client, state_store=runtime.store)

    assert [target.device_id if target else None for target in targets] == ["speaker-1", None]
    assert status_pulses == [("set_target", None, True, True), ("clear_target", None, True, True)]
