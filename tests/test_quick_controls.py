"""Volume, play and pause: straight to Spotify, one question per look, and still the truth when it goes wrong."""

import asyncio
import time

import httpx
import pytest

from app import runtime
from app.spotify import SpotifyClient
from slow_spotify import DEVICE, Bridge, SlowSpotify

PLAYER, DEVICES, VOLUME = "/me/player", "/me/player/devices", "/me/player/volume"
PLAY, PAUSE, QUEUE = "/me/player/play", "/me/player/pause", "/me/player/queue"
NO_DEVICE = {"error": {"status": 404, "message": "Player command failed: No active device found"}}


def volume(percent):
    return ("volume_set", {"volume_percent": percent})


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify())
    await bridge.start()
    return bridge


@pytest.mark.parametrize(("command", "path"), [(volume(40), VOLUME), ("pause", PAUSE), ("play_pause", PAUSE), ("play", PLAY)])
async def test_two_requests_when_the_speaker_is_known(made, command, path):
    await made.press(command)
    assert made.spotify.paths() == [path, PLAYER]
    result = made.results()[-1]
    assert (result["ok"], result["state_confirmed"], result["phase"]) == (True, True, "confirmed")


async def test_play_after_a_pause_needs_no_device_list(made):
    await made.press("pause")
    made.spotify.asked.clear()
    await made.press("play_pause")
    assert made.spotify.paths() == [PLAY, PLAYER]
    assert made.broker.current_state.is_playing is True


async def test_the_next_song_and_the_heart_stay_known(made):
    before = made.broker.current_state
    assert before.next_track and before.upcoming
    await made.press(volume(40))
    after = made.broker.current_state
    assert (after.next_track, after.upcoming, after.item_saved) == (before.next_track, before.upcoming, before.item_saved)
    assert (after.queue_known, after.queue_left) == (before.queue_known, before.queue_left)


async def test_the_player_is_asked_until_it_names_the_new_volume(made):
    made.spotify.older["volume"] = 30
    asyncio.get_running_loop().call_later(0.4, made.spotify.older.clear)
    await made.press(volume(40))
    assert made.results()[-1]["state_confirmed"] is True
    assert made.shown("volume_percent") == [40]  # Never the old one, which would jump back on the glass.
    assert set(made.spotify.paths()) == {VOLUME, PLAYER}


async def test_what_never_comes_is_said(made):
    made.spotify.older["is_playing"] = True
    await made.press("pause")
    result = made.results()[-1]
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "failed")
    assert made.shown("playing") == [True]


@pytest.mark.parametrize("command", [volume(40), "pause"])
async def test_a_player_that_is_gone_is_looked_for(made, command):
    path = PAUSE if command == "pause" else VOLUME
    made.spotify.failures[path] = [404]
    await made.press(command)
    assert made.spotify.paths()[:3] == [path, DEVICES, path]
    assert made.results()[-1]["ok"] is True


@pytest.mark.parametrize("command", [volume(40), "pause"])
async def test_a_speaker_that_is_gone_gets_its_true_error(made, monkeypatch, command):
    path = PAUSE if command == "pause" else VOLUME
    real = made.spotify.act

    def gone(asked, request):
        if asked == path:
            return httpx.Response(404, json=NO_DEVICE)
        return httpx.Response(200, json={"devices": []}) if asked == DEVICES else real(asked, request)

    made.spotify.act = gone
    await made.press(command)
    result = made.results()[-1]
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "device_gone")


@pytest.mark.parametrize("change", [{"device_id": "other"}, {"device_is_active": False}, {"device_volume_percent": 0}])
@pytest.mark.parametrize("command", [volume(40), "pause"])
async def test_what_the_last_look_showed_makes_no_detour(made, change, command):
    made.broker.current_state = made.broker.current_state.model_copy(update=change)
    made.broker.last_playback_check_monotonic -= 60
    await made.press(command)
    assert DEVICES not in made.spotify.paths()


async def test_a_muted_speaker_can_be_turned_up_at_once(made, monkeypatch):
    made.broker.current_state = made.broker.current_state.model_copy(update={"device_volume_percent": 0})
    await made.press(volume(20))
    assert made.spotify.paths()[0] == VOLUME


async def test_a_named_speaker_is_used(made):
    await made.press(("pause", {"device_id": "speaker"}))
    assert made.spotify.asked[0][1:] == (PAUSE, {"device_id": DEVICE["id"]})


async def test_a_new_song_during_the_command_gets_its_queue(made):
    made.spotify.moves.append((time.monotonic(), 1))
    await made.press(volume(40))
    assert QUEUE in made.spotify.paths()
    assert (made.broker.current_state.item_id, made.broker.current_state.next_track["id"]) == ("b", "c")


async def test_a_newer_volume_ends_the_check_of_the_older_one(made):
    made.spotify.older["volume"] = 30
    press = asyncio.ensure_future(made.press(volume(35), volume(45), gap=0.15))
    await asyncio.sleep(0.3)
    made.spotify.older.clear()
    await press
    first, last = made.results()
    assert (first["ok"], first["confirmation_reason"]) == (True, "superseded_by_newer_volume")
    assert (last["ok"], last["confirmation_reason"]) == (True, "volume_matches")
    assert made.shown("volume_percent") == [45]


async def test_shuffle_asks_for_the_new_order(made):
    real = made.spotify.act

    def act(path, request):
        if path == "/me/player/shuffle":
            made.spotify.shuffle = True
            return httpx.Response(204)
        return real(path, request)

    made.spotify.act = act
    await made.press(("shuffle_set", {"enabled": True}))
    assert made.spotify.paths()[:2] == ["/me/player/shuffle", PLAYER]
    assert QUEUE in made.spotify.paths()
    assert made.broker.current_state.shuffle_state is True


async def test_connections_outlive_the_gap_between_polls():
    client = SpotifyClient(runtime.settings)
    try:
        pool = client._http._transport._pool
        assert pool._keepalive_expiry > 2 * runtime.settings.spotify_background_poll_interval_seconds or pool._keepalive_expiry >= 120
    finally:
        await client.close()


def restricted(made, path):
    """As Spotify does it: a wish that is already true is refused."""
    real = made.spotify.act

    def act(asked, request):
        if asked == path:
            return httpx.Response(403, json={"error": {"status": 403, "message": "Player command failed: Restriction violated"}})
        return real(asked, request)

    made.spotify.act = act


@pytest.mark.parametrize(("command", "path", "playing"), [("play", PLAY, True), ("pause", PAUSE, False)])
@pytest.mark.parametrize("late", [False, True])
async def test_what_is_already_so_is_no_refusal(made, command, path, playing, late):
    made.spotify.is_playing = playing
    made.broker.current_state = made.broker.current_state.model_copy(update={"is_playing": not playing})
    restricted(made, path)
    if late:
        made.spotify.older["is_playing"] = not playing
        asyncio.get_running_loop().call_later(0.2, made.spotify.older.clear)
    await made.press(command)
    result = made.results()[-1]
    assert (result["ok"], result["state_confirmed"]) == (True, True)
    assert made.broker.current_state.is_playing is playing


@pytest.mark.parametrize(("command", "path", "playing"), [("play", PLAY, False), ("pause", PAUSE, True)])
async def test_a_real_refusal_is_told(made, command, path, playing):
    made.spotify.is_playing = playing
    restricted(made, path)
    await made.press(command)
    result = made.results()[-1]
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "not_allowed")
    assert made.spotify.paths().count(path) == 1


@pytest.mark.parametrize("presses", [2, 3, 4, 7])
@pytest.mark.parametrize("gap", [0.0, 0.03, 0.12])
async def test_quick_switches_show_only_the_last(monkeypatch, presses, gap):
    """Pressed on and off faster than Spotify answers: no state between goes to the knob."""
    made = Bridge(monkeypatch, SlowSpotify(latency=0.2))
    await made.start()
    wanted = [("pause", "play")[number % 2] for number in range(presses)]
    await made.press(*wanted, gap=gap)
    playing = wanted[-1] == "play"
    assert made.spotify.is_playing is playing
    assert made.shown("playing") == [playing]
    assert [result["ok"] for result in made.results()] == [True] * presses
    sent = [path for path in made.spotify.paths() if path in (PLAY, PAUSE)]
    assert sent[-1] == (PLAY if playing else PAUSE)
    if presses == 7:
        assert len(sent) < presses


async def test_a_skip_between_keeps_its_place(made):
    await made.press("pause", "next", "play")
    assert [path for path in made.spotify.paths() if path in (PLAY, PAUSE, "/me/player/next")] == [
        PAUSE, "/me/player/next", PLAY
    ]
    assert made.broker.current_state.is_playing is True


async def test_a_play_that_names_something_is_never_left_out(made):
    await made.press(("play", {"context_uri": "spotify:playlist:p"}), "pause")
    assert [path for path in made.spotify.paths() if path in (PLAY, PAUSE)] == [PLAY, PAUSE]


async def test_a_player_that_is_late_is_asked_again(made):
    """ "Restriction violated" right after the opposite: the player has not noticed that one yet."""
    await made.press("pause")
    real, refused = made.spotify.act, []

    def act(asked, request):
        if asked == PLAY and len(refused) < 2:
            refused.append(asked)
            return httpx.Response(403, json={"error": {"status": 403, "message": "Player command failed: Restriction violated"}})
        return real(asked, request)

    made.spotify.act = act
    made.spotify.older["is_playing"] = True
    await made.press("play")
    assert (len(refused), made.spotify.is_playing, made.results()[-1]["ok"]) == (2, True, True)
