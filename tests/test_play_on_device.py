import asyncio
import json
import time

import httpx
import pytest

from app import command_flow, device_targets, runtime
from app.errors import DeviceNotSafeForControl, StartOutcomeUnclear
from app.config import Settings
from app.errors import error_code_for_exception
from app.models import PlaybackSnapshot


PLAYLIST = "spotify:playlist:new"


def refusal(status, message="Device not found"):
    request = httpx.Request("PUT", "https://api.spotify.com/v1/me/player/play")
    response = httpx.Response(status, json={"error": {"status": status, "message": message}}, request=request)
    return httpx.HTTPStatusError(message, request=request, response=response)


def playing(device_id, context_uri, *, item="t1", is_playing=True, progress_ms=1_000):
    return PlaybackSnapshot(
        is_playing=is_playing,
        item_id=item,
        item_uri=f"spotify:track:{item}",
        progress_ms=progress_ms,
        device_id=device_id,
        raw={"context": {"type": "playlist", "uri": context_uri} if context_uri else None},
    )


class FakeSpotify:
    spotify_configured = True
    refresh_token_source = "runtime"

    def __init__(self, states, *, refusals=(), player=(None,), **failures):
        self.states = list(states)
        self.refusals = list(refusals)
        self.player = list(player)
        self.failures = failures
        self.reads = 0
        self.calls = []
        self.device_items = [
            {"id": "kitchen", "name": "Kitchen", "is_active": True, "supports_volume": True, "volume_percent": 20},
            {"id": "office", "name": "Office", "is_active": False, "supports_volume": True, "volume_percent": 20},
            {"id": "locked", "name": "Locked", "is_active": False, "is_restricted": True},
        ]

    async def devices(self):
        return {"devices": self.device_items}

    async def play(self, body=None, device_id=None):
        self.calls.append(("play", body, device_id))
        error = self.refusals.pop(0) if self.refusals else None
        if error is not None:
            raise error

    async def transfer_playback(self, device_id, play=True):
        self.calls.append(("transfer", device_id, play))
        self._fail("transfer")

    async def pause(self, device_id=None):
        self.calls.append(("pause", device_id))
        self._fail("pause")

    async def playback_state(self):
        self.reads += 1
        self._fail("playback_state")
        return self.player.pop(0) if len(self.player) > 1 else self.player[0]

    def _fail(self, name):
        failures = self.failures.get(name)
        error = failures.pop(0) if failures else None
        if error is not None:
            raise error

    async def current_playback(self):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]


@pytest.fixture
def bridge(monkeypatch):
    targets = []
    monkeypatch.setattr(runtime.store, "set_target_device", targets.append)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: None)
    monkeypatch.setattr(command_flow, "PLAY_ON_DEVICE_SETTLE_SECONDS", 0)
    monkeypatch.setattr(command_flow, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(command_flow, "WATCH_STEP_SECONDS", 0.01)
    monkeypatch.setattr(runtime.settings, "command_followup_refresh_profiles_seconds", "play_on_device=0.01,0.02")
    monkeypatch.setattr(device_targets, "cached_devices", None)
    before = playing("kitchen", "spotify:playlist:old", item="old", progress_ms=90_000)
    monkeypatch.setattr(runtime.broker, "current_state", before)

    def install(client):
        monkeypatch.setattr(runtime, "spotify", client)
        return client, targets

    return install


def start(**fields):
    return {"type": "select_source", "request_id": "r", "uri": PLAYLIST, "device_id": "office", "transfer": True, **fields}


@pytest.mark.asyncio
async def test_combined_start_uses_one_spotify_command(bridge):
    client, targets = bridge(FakeSpotify([playing("office", PLAYLIST)]))

    result = await command_flow.handle_mqtt_command(start())

    assert client.calls == [("play", {"context_uri": PLAYLIST}, "office")]
    assert result["ok"] is True
    assert result["confirmation_reason"] == "context_matches"
    assert result["observed_device_id"] == "office"
    assert result["device_refresh_ok"] is True
    assert [target.device_id for target in targets] == ["office"]


@pytest.mark.asyncio
async def test_combined_start_waits_for_source_and_device(bridge):
    states = [
        playing("kitchen", "spotify:playlist:old", item="old", progress_ms=91_000),
        playing("office", "spotify:playlist:old", item="old", progress_ms=91_000),
        playing("office", PLAYLIST),
    ]
    bridge(FakeSpotify(states))

    result = await command_flow.handle_mqtt_command(start())

    assert result["ok"] is True
    assert result["observed_track_id"] == "t1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (playing("kitchen", PLAYLIST), "device_mismatch"),
        (playing("office", "spotify:playlist:old", item="old"), "context_mismatch"),
        (playing("office", PLAYLIST, is_playing=False), "playback_not_started"),
        # The previous track without a context is no proof, also on the right speaker.
        (playing("office", None, item="old", progress_ms=91_000), "context_unavailable"),
    ],
)
async def test_combined_start_is_not_confirmed_by_half_a_match(bridge, state, reason):
    bridge(FakeSpotify([state]))

    result = await command_flow.handle_mqtt_command(start())

    assert result["ok"] is False
    assert result["confirmation_reason"] == reason
    assert result["error_envelope"]["code"] == "failed"


OLD_MUSIC = playing("kitchen", "spotify:playlist:old", item="old", progress_ms=91_000)
PLAY_NEW = ("play", {"context_uri": PLAYLIST}, "office")
EMPTY_404 = httpx.HTTPStatusError(
    "404",
    request=httpx.Request("PUT", "https://api.spotify.com/v1/me/player/play"),
    response=httpx.Response(404, request=httpx.Request("PUT", "https://api.spotify.com/v1/me/player/play")),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [refusal(404), refusal(404, "No active device found"), EMPTY_404])
async def test_sleeping_speaker_is_woken_by_a_transfer(bridge, error):
    client, targets = bridge(FakeSpotify([playing("office", PLAYLIST)], refusals=[error]))

    result = await command_flow.handle_mqtt_command(start())

    assert client.calls == [PLAY_NEW, ("transfer", "office", False), PLAY_NEW]
    assert result["ok"] is True
    assert [target.device_id for target in targets] == ["office"]


@pytest.mark.asyncio
async def test_other_music_is_paused_before_the_transfer(bridge):
    client, _ = bridge(FakeSpotify([playing("office", PLAYLIST)], refusals=[refusal(404)], player=[OLD_MUSIC]))

    result = await command_flow.handle_mqtt_command(start())

    assert client.calls == [PLAY_NEW, ("pause", "kitchen"), ("transfer", "office", False), PLAY_NEW]
    assert result["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "Resource not found"), (404, "Non existing id"), (403, "Player command failed: Premium required"), (400, "Bad")],
)
async def test_a_refusal_about_something_else_moves_nothing(bridge, status, message):
    client, targets = bridge(FakeSpotify([None], refusals=[refusal(status, message)], player=[OLD_MUSIC]))

    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())

    assert client.calls == [PLAY_NEW]
    assert targets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [refusal(502), httpx.ReadTimeout("slow")])
async def test_a_start_hidden_by_a_server_error_is_not_repeated(bridge, error):
    started = playing("office", PLAYLIST)
    client, targets = bridge(FakeSpotify([started], refusals=[error], player=[started]))

    result = await command_flow.handle_mqtt_command(start())

    assert client.calls == [PLAY_NEW]
    assert result["ok"] is True
    assert [target.device_id for target in targets] == ["office"]


@pytest.mark.asyncio
async def test_a_real_server_error_earns_one_more_try_without_a_transfer(bridge):
    client, _ = bridge(FakeSpotify([playing("office", PLAYLIST)], refusals=[refusal(502)], player=[OLD_MUSIC]))
    assert (await command_flow.handle_mqtt_command(start()))["ok"] is True
    assert client.calls == [PLAY_NEW, PLAY_NEW]

    client, targets = bridge(FakeSpotify([None], refusals=[refusal(502), refusal(503)], player=[OLD_MUSIC]))
    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())
    assert client.calls == [PLAY_NEW, PLAY_NEW]
    assert len(targets) == 1  # From the first, successful start.


@pytest.mark.asyncio
async def test_an_unreadable_player_stops_further_attempts(bridge):
    client, _ = bridge(FakeSpotify([None], refusals=[refusal(502)], playback_state=[refusal(500)]))
    with pytest.raises(StartOutcomeUnclear) as caught:
        await command_flow.handle_mqtt_command(start())
    assert client.calls == [PLAY_NEW]
    assert error_code_for_exception(caught.value) == "spotify_busy"

    client, _ = bridge(FakeSpotify([None], refusals=[refusal(404)], playback_state=[refusal(500)]))
    with pytest.raises(httpx.HTTPStatusError) as refused:
        await command_flow.handle_mqtt_command(start())
    assert client.calls == [PLAY_NEW]
    assert error_code_for_exception(refused.value) == "device_gone"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [refusal(404, "Resource not found"), refusal(404), refusal(429)])
async def test_old_music_returns_when_the_start_fails_after_the_transfer(bridge, error):
    client, targets = bridge(FakeSpotify([OLD_MUSIC], refusals=[refusal(404), error], player=[OLD_MUSIC]))

    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())

    assert client.calls[-3:] == [("transfer", "office", False), PLAY_NEW, ("transfer", "kitchen", True)]
    assert targets == []


@pytest.mark.asyncio
async def test_nothing_is_started_by_the_failure_when_nothing_played_before(bridge):
    client, _ = bridge(FakeSpotify([None], refusals=[refusal(404), refusal(404, "Resource not found")]))

    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())

    assert client.calls == [PLAY_NEW, ("transfer", "office", False), PLAY_NEW]


@pytest.mark.asyncio
async def test_a_refused_pause_changes_nothing_and_an_unclear_one_resumes(bridge):
    client, _ = bridge(FakeSpotify([None], refusals=[refusal(404)], player=[OLD_MUSIC], pause=[refusal(403)]))
    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())
    assert client.calls == [PLAY_NEW, ("pause", "kitchen")]

    client, _ = bridge(FakeSpotify([None], refusals=[refusal(404)], player=[OLD_MUSIC], pause=[refusal(502)]))
    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())
    assert client.calls == [PLAY_NEW, ("pause", "kitchen"), ("play", None, "kitchen")]


@pytest.mark.asyncio
async def test_music_that_cannot_return_is_reported(bridge):
    client, _ = bridge(
        FakeSpotify([None], refusals=[refusal(404)], player=[OLD_MUSIC], transfer=[refusal(429), refusal(429)])
    )

    with pytest.raises(StartOutcomeUnclear, match="previous music stays paused") as caught:
        await command_flow.handle_mqtt_command(start())

    assert error_code_for_exception(caught.value) == "spotify_busy"


class LivePlayer(FakeSpotify):
    """One Spotify session with a speaker, a source and a playing state. The office is asleep.

    `starts` says what happens to each start in the office after it woke up: "ok", "lost" (server error,
    nothing happens), or a number of seconds after which a start hidden by a server error takes effect.
    """

    def __init__(self, *starts, unreadable=None, old=OLD_MUSIC):
        super().__init__([None])
        self.starts = list(starts)
        self.unreadable = unreadable
        self.old = old
        self.awake = False
        self.session = ["kitchen", old.raw["context"], True]
        self.tried = False

    def snapshot(self):
        device, context, is_playing = self.session
        uri = context["uri"] if context else None
        if uri == PLAYLIST:
            return playing(device, uri, is_playing=is_playing)
        return self.old.model_copy(update={"device_id": device, "is_playing": is_playing})

    async def play(self, body=None, device_id=None):
        self.calls.append(("play", body, device_id))
        if device_id == "office" and not self.awake:
            raise refusal(404)
        if body and body.get("context_uri") == PLAYLIST:
            self.tried = True
            outcome = self.starts.pop(0)
            if outcome == "ok":
                self.session = ["office", {"uri": PLAYLIST}, True]
                return
            if outcome != "lost":
                loop = asyncio.get_running_loop()
                loop.call_later(outcome, lambda: setattr(self, "session", ["office", {"uri": PLAYLIST}, True]))
            raise refusal(502)
        if body:
            self.session = [device_id, self.old.raw["context"], True]
        else:
            self.session = [device_id, self.session[1], True]

    async def pause(self, device_id=None):
        self.calls.append(("pause", device_id))
        self.session[2] = False

    async def transfer_playback(self, device_id, play=True):
        self.calls.append(("transfer", device_id, play))
        self.awake = True
        self.session = [device_id, self.session[1], self.session[2] or play]

    async def playback_state(self):
        self.reads += 1
        if self.tried and self.unreadable is not None:
            if self.unreadable == "waits":
                await asyncio.sleep(60)
            raise self.unreadable
        return self.snapshot()

    async def current_playback(self):
        return self.snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize("starts", [("lost", "ok"), (0.02, "lost"), ("lost", 0.02)])
async def test_a_late_start_after_the_move_is_found(bridge, starts):
    client, targets = bridge(LivePlayer(*starts))

    result = await command_flow.handle_mqtt_command(start())

    assert result["ok"] is True
    assert client.session == ["office", {"uri": PLAYLIST}, True]
    assert ("transfer", "kitchen", True) not in client.calls
    assert [target.device_id for target in targets] == ["office"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unreadable", [None, refusal(500), json.JSONDecodeError("html", "", 0), httpx.ReadTimeout("slow"), "waits"]
)
async def test_two_lost_starts_end_with_the_old_music_in_the_old_room(bridge, monkeypatch, unreadable):
    monkeypatch.setattr(command_flow, "READ_LIMIT_SECONDS", 0.02)
    client, targets = bridge(LivePlayer("lost", "lost", unreadable=unreadable))

    with pytest.raises(httpx.HTTPStatusError) as caught:
        await command_flow.handle_mqtt_command(start())

    assert client.calls.count(PLAY_NEW) == 3
    assert client.session == ["kitchen", OLD_MUSIC.raw["context"], True]
    assert error_code_for_exception(caught.value) == "spotify_busy"
    assert targets == []


@pytest.mark.asyncio
async def test_unreadable_session_is_replaced_by_name(bridge):
    """The new source may have started unseen. Moving the session would play it in the old room."""
    client, _ = bridge(LivePlayer(0, "lost", unreadable=refusal(500)))

    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())

    body = {"context_uri": "spotify:playlist:old", "offset": {"uri": "spotify:track:old"}, "position_ms": 91_000}
    assert client.calls[-1] == ("play", body, "kitchen")
    assert client.session == ["kitchen", OLD_MUSIC.raw["context"], True]


@pytest.mark.asyncio
async def test_a_loaded_but_silent_new_source_is_continued_not_moved_back(bridge):
    class Silent(LivePlayer):
        async def play(self, body=None, device_id=None):
            try:
                await super().play(body, device_id)
            except httpx.HTTPStatusError:
                if self.tried:
                    self.session = ["office", {"uri": PLAYLIST}, False]
                raise

    client, _ = bridge(Silent("lost", "lost"))

    result = await command_flow.handle_mqtt_command(start())

    assert client.calls[-1] == ("play", None, "office")
    assert client.session == ["office", {"uri": PLAYLIST}, True]
    assert result["ok"] is True


@pytest.mark.asyncio
async def test_a_long_wait_ends_with_the_old_music(bridge, monkeypatch):
    monkeypatch.setattr(command_flow, "MOVE_LIMIT_SECONDS", 0.3)
    monkeypatch.setattr(command_flow, "BRING_BACK_SECONDS", 0.2)

    class Limited(LivePlayer):
        async def play(self, body=None, device_id=None):
            if self.awake and device_id == "office":
                await asyncio.sleep(60)
            await super().play(body, device_id)

    client, _ = bridge(Limited())
    started_at = time.monotonic()
    with pytest.raises(TimeoutError) as caught:
        await command_flow.handle_mqtt_command(start())

    assert time.monotonic() - started_at < 1
    assert client.session == ["kitchen", OLD_MUSIC.raw["context"], True]
    assert error_code_for_exception(caught.value) == "spotify_busy"


@pytest.mark.asyncio
async def test_a_wait_that_never_ends_still_frees_the_command_lock(bridge, monkeypatch):
    monkeypatch.setattr(command_flow, "MOVE_LIMIT_SECONDS", 0.2)
    monkeypatch.setattr(command_flow, "BRING_BACK_SECONDS", 0.1)

    class Stuck(LivePlayer):
        async def transfer_playback(self, device_id, play=True):
            await asyncio.sleep(60)

    bridge(Stuck())
    started_at = time.monotonic()
    with pytest.raises(StartOutcomeUnclear, match="stays paused"):
        await command_flow.handle_mqtt_command(start())
    assert time.monotonic() - started_at < 1


@pytest.mark.asyncio
async def test_same_source_goes_back_when_the_move_fails(bridge):
    same = playing("kitchen", PLAYLIST, item="old", progress_ms=91_000)
    client, _ = bridge(
        FakeSpotify([same], refusals=[refusal(404)], player=[same, same], transfer=[refusal(404)])
    )
    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())
    assert client.calls[-1] == ("transfer", "kitchen", True)


@pytest.mark.asyncio
async def test_a_pause_that_never_happened_is_not_reported_as_silence(bridge):
    client, _ = bridge(
        FakeSpotify([OLD_MUSIC], refusals=[refusal(404), refusal(403)], player=[OLD_MUSIC], pause=[refusal(502)])
    )
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await command_flow.handle_mqtt_command(start())
    assert caught.value.response.status_code == 502
    assert client.calls[-1] == ("play", None, "kitchen")


@pytest.mark.asyncio
async def test_the_way_back_survives_one_server_error(bridge):
    client, _ = bridge(
        FakeSpotify(
            [OLD_MUSIC],
            refusals=[refusal(404), refusal(404, "Resource not found")],
            player=[OLD_MUSIC],
            transfer=[None, refusal(502)],
        )
    )
    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())
    assert client.calls[-2:] == [("transfer", "kitchen", True)] * 2


@pytest.mark.asyncio
async def test_music_on_a_speaker_without_an_id_is_not_interrupted(bridge):
    unknown = OLD_MUSIC.model_copy(update={"device_id": None})
    client, _ = bridge(FakeSpotify([None], refusals=[refusal(404)], player=[unknown]))

    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())

    assert client.calls == [PLAY_NEW]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 429])
async def test_combined_start_does_not_repeat_a_hopeless_request(bridge, status):
    client, targets = bridge(FakeSpotify([None], refusals=[refusal(status)]))

    with pytest.raises(httpx.HTTPStatusError):
        await command_flow.handle_mqtt_command(start())

    assert len(client.calls) == 1
    assert targets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("device_id", "code"), [("gone", "device_gone"), ("locked", "not_allowed")])
async def test_combined_start_refuses_an_unusable_device(bridge, device_id, code):
    client, targets = bridge(FakeSpotify([None]))

    with pytest.raises(DeviceNotSafeForControl) as caught:
        await command_flow.handle_mqtt_command(start(device_id=device_id))

    assert client.calls == []
    assert targets == []
    assert error_code_for_exception(caught.value) == code


@pytest.mark.asyncio
async def test_combined_start_needs_a_device(bridge):
    bridge(FakeSpotify([None]))

    with pytest.raises(ValueError, match="requires device_id"):
        await command_flow.handle_mqtt_command(start(device_id=None))


@pytest.mark.asyncio
async def test_combined_library_item_checks_the_exact_track(bridge):
    client, _ = bridge(FakeSpotify([playing("office", PLAYLIST, item="wanted")]))

    result = await command_flow.handle_mqtt_command(
        {
            "type": "play_library_item",
            "context_uri": PLAYLIST,
            "item_uri": "spotify:track:wanted",
            "device_id": "office",
            "transfer": True,
        }
    )

    assert client.calls == [
        ("play", {"context_uri": PLAYLIST, "offset": {"uri": "spotify:track:wanted"}}, "office")
    ]
    assert result["confirmation_reason"] == "item_matches"


@pytest.mark.asyncio
async def test_old_knob_flow_with_transfer_and_select_source_is_unchanged(bridge):
    old_music = playing("office", "spotify:playlist:old", item="old")
    client, targets = bridge(FakeSpotify([old_music, playing("office", PLAYLIST)]))

    transfer = await command_flow.handle_mqtt_command(
        {"type": "transfer", "device_id": "office", "play": True, "set_target": True}
    )
    select = await command_flow.handle_mqtt_command({"type": "select_source", "uri": PLAYLIST, "device_id": "office"})

    assert client.calls == [("transfer", "office", True), ("play", {"context_uri": PLAYLIST}, "office")]
    assert transfer["confirmation_reason"] == "device_and_playing_match"
    assert select["confirmation_reason"] == "context_matches"
    assert "device_refresh_ok" not in select
    assert [target.device_id for target in targets] == ["office"]


def test_last_checkpoint_fits_the_knob_timeout():
    assert max(Settings(_env_file=None).play_on_device_refresh_delays) <= 3
    older = Settings(COMMAND_FOLLOWUP_REFRESH_PROFILES_SECONDS="next=0.2", _env_file=None)
    assert older.play_on_device_refresh_delays == (0.3, 0.9, 1.8, 3.0)


@pytest.mark.asyncio
async def test_acceptance_is_known_before_the_confirmation(bridge, monkeypatch):
    client, _ = bridge(FakeSpotify([playing("office", PLAYLIST)]))
    seen = []
    monkeypatch.setattr(runtime.broker, "mark_mqtt_command_accepted", lambda: seen.append(list(client.calls)))

    await command_flow.handle_mqtt_command(start())

    assert seen == [[PLAY_NEW]]
