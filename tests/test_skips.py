"""Quick presses of next and previous, against a Spotify that is slow and late."""

import asyncio
import json

import httpx
import pytest

from app import runtime, skips
from app.broker import StatePoller
from slow_spotify import Bridge, SlowSpotify
from test_play_history import song, track

NEXT, PREVIOUS, PLAYER = "/me/player/next", "/me/player/previous", "/me/player"
SEEK, PLAY = "/me/player/seek", "/me/player/play"
DEVICES, QUEUE, VOLUME = "/me/player/devices", "/me/player/queue", "/me/player/volume"


@pytest.fixture(autouse=True)
def short_pauses(monkeypatch):
    monkeypatch.setattr(skips, "CHECK_PAUSES", tuple(pause / 5 for pause in skips.CHECK_PAUSES))


async def bridge(monkeypatch, *, display=True, target=True, **spotify):
    made = Bridge(monkeypatch, SlowSpotify(**spotify), display=display, target=target)
    await made.start()
    return made


def commands(made):
    return [path for path in made.spotify.paths() if path in (NEXT, PREVIOUS, VOLUME)]


async def test_three_quick_skips_get_one_check(monkeypatch):
    made = await bridge(monkeypatch, late=0.15)
    await made.press("next", "next", "next", gap=0.02)

    paths = made.spotify.paths()
    assert paths[:3] == [NEXT] * 3
    assert paths.count(NEXT) == 3
    assert DEVICES not in paths
    assert paths.count(QUEUE) == paths.count("/me/tracks/contains") == 1
    assert [state[1:] for state in made.states()] == [("d", "e")]
    assert made.broker.state_held is False


async def test_each_skip_is_answered_once_when_spotify_took_it(monkeypatch):
    made = await bridge(monkeypatch, late=0.3)
    await made.press("next", "next", "next")
    assert [result["request_id"] for result in made.results()] == ["r1", "r2", "r3"]
    for result in made.results():
        assert (result["ok"], result["phase"], result["state_confirmed"]) == (True, "accepted", False)
        assert result["confirmation_reason"] == "deadline_reached"
    assert max(at for _, at in made.result_times()) < made.states()[0][0]


async def test_an_older_knob_gets_one_final_result_for_each(monkeypatch):
    made = await bridge(monkeypatch, display=False, late=0.1)
    await made.press("next", "next")
    first, last = made.results()
    assert (first["request_id"], first["ok"], first["phase"]) == ("r1", True, "accepted")
    assert first["confirmation_reason"] == "another_skip_follows"
    assert "state_confirmed" not in first  # It would show that as a failure.
    assert (last["request_id"], last["ok"], last["state_confirmed"]) == ("r2", True, True)


async def test_a_skip_during_the_check_goes_on_with_it(monkeypatch):
    made = await bridge(monkeypatch, late=0.25)
    await made.press("next", "next", gap=0.12)
    assert commands(made) == [NEXT, NEXT]
    assert [state[1:] for state in made.states()] == [("c", "d")]


async def test_other_commands_keep_their_place(monkeypatch):
    made = await bridge(monkeypatch)
    await made.press("next", ("volume_set", {"volume_percent": 40}), "next", "next")
    assert commands(made) == [NEXT, VOLUME, NEXT, NEXT]
    assert made.states()[-1][1:] == ("d", "e")
    assert made.broker.current_state.device_volume_percent == 40


async def test_next_and_previous_keep_their_order(monkeypatch):
    made = await bridge(monkeypatch, late=0.05)
    await made.press("next", "next", "previous")
    assert commands(made) == [NEXT, NEXT, PREVIOUS]
    assert made.states()[-1][1:] == ("b", "c")


async def test_the_same_message_twice_skips_once(monkeypatch):
    made = await bridge(monkeypatch, display=False)
    await asyncio.gather(made.send("next", "same"), made.send("next", "same"))
    assert commands(made) == [NEXT]
    assert [result["state_confirmed"] for result in made.results()] == [True, True]


@pytest.mark.parametrize("answer", ["lost", 502])
async def test_an_unclear_answer_is_not_sent_again(monkeypatch, answer):
    made = await bridge(monkeypatch)
    made.spotify.failures[NEXT] = [answer]
    await made.press("next")
    assert commands(made) == [NEXT]
    assert [result["ok"] for result in made.results()] == [False]
    # But the knob learns what became of it.
    assert made.states()[-1][1] == ("b" if answer == "lost" else "a")
    assert made.broker.state_held is False


async def test_an_unclear_answer_does_not_stop_the_others(monkeypatch):
    made = await bridge(monkeypatch)
    made.spotify.failures[NEXT] = ["lost"]
    await made.press("next", "next", "next")
    assert commands(made) == [NEXT] * 3
    assert {result["request_id"]: result["ok"] for result in made.results()} == {"r1": False, "r2": True, "r3": True}
    assert made.states()[-1][1:] == ("d", "e")


async def test_a_refused_last_skip_still_shows_those_before(monkeypatch):
    made = await bridge(monkeypatch)
    real = made.spotify.act

    def refuse_the_second(path, request):
        if path == NEXT and made.spotify.paths().count(NEXT) == 2:
            return httpx.Response(403, json={})
        return real(path, request)

    made.spotify.act = refuse_the_second
    await made.press("next", "next")
    assert {result["request_id"]: result["ok"] for result in made.results()} == {"r1": True, "r2": False}
    assert made.states()[-1][1:] == ("b", "c")
    assert made.broker.state_held is False


async def test_no_player_is_the_only_answer_after_which_it_is_sent_again(monkeypatch):
    made = await bridge(monkeypatch)
    made.spotify.failures[NEXT] = [404]
    await made.press("next")
    assert made.spotify.paths()[:3] == [NEXT, DEVICES, NEXT]
    assert made.spotify.asked[2][2] == {"device_id": "speaker"}
    assert len(made.spotify.moves) == 2


async def test_an_old_look_costs_no_question(monkeypatch):
    made = await bridge(monkeypatch)
    made.broker.last_playback_check_monotonic -= 60
    await made.press("next", "next", "next")
    assert made.spotify.paths()[:3] == [NEXT, NEXT, NEXT]
    assert DEVICES not in made.spotify.paths()


async def test_the_regular_poll_does_not_show_the_songs_between(monkeypatch):
    made = await bridge(monkeypatch, late=0.2)
    poller = StatePoller(made.client.current_playback, made.broker, 5)

    async def poll():
        for _ in range(12):
            await poller.poll_once()
            await asyncio.sleep(0.02)

    started_before = asyncio.ensure_future(poller.poll_once())
    await asyncio.sleep(0)
    polls = asyncio.ensure_future(poll())
    await made.press("next", "next")
    await asyncio.gather(started_before, polls)
    assert [state[1:] for state in made.states()] == [("c", "d")]


async def test_a_queue_of_another_song_does_not_erase_what_comes_next(monkeypatch):
    """The regular poll, right after a skip from somewhere else."""
    made = await bridge(monkeypatch, late=0.3)
    made.spotify.act(NEXT, None)
    await asyncio.sleep(0.2)
    await made.broker.publish_if_changed(await made.client.current_playback(), force=True)
    state = made.broker.current_state
    assert (state.item_id, state.next_track["id"]) == ("a", "b")


async def test_a_song_that_never_comes_is_a_late_failure(monkeypatch):
    made = await bridge(monkeypatch, late=60, latency=0.01)
    await made.press("next")
    early, late = made.results()
    assert (early["ok"], early["phase"]) == (True, "accepted")
    assert (late["late"], late["ok"], late["confirmation_reason"]) == (True, False, "track_unchanged")
    assert made.spotify.paths().count(NEXT) == 1
    assert made.spotify.paths().count(PLAYER) == len(skips.CHECK_PAUSES)
    assert made.states()[-1][1:] == ("a", "b")


async def test_the_volume_does_not_wait_long_for_a_song_that_does_not_come(monkeypatch):
    monkeypatch.setattr(skips, "OTHERS_WAIT_SECONDS", 0.1)
    made = await bridge(monkeypatch, late=60, latency=0.01)
    await made.press("next", ("volume_set", {"volume_percent": 40}))
    before_volume = made.spotify.paths()[: made.spotify.paths().index(VOLUME)]
    assert before_volume.count(PLAYER) < len(skips.CHECK_PAUSES)


async def test_the_volume_is_heard_while_a_skip_is_checked(monkeypatch):
    made = await bridge(monkeypatch, late=0.6)
    await made.press("next", ("volume_set", {"volume_percent": 40}))
    asked = made.spotify.asked
    volume_at = next(at for at, path, _ in asked if path == VOLUME)
    skip_at = next(at for at, path, _ in asked if path == NEXT)
    assert volume_at - skip_at < 0.3  # The song shows after 0.6.
    assert made.spotify.paths().count(VOLUME) == 1
    assert [result["ok"] for result in made.results()] == [True, True]
    assert made.states()[-1][1:] == ("b", "c")
    assert made.broker.current_state.device_volume_percent == 40


async def test_a_volume_on_its_way_when_the_check_ends_is_not_sent_twice(monkeypatch):
    made = await bridge(monkeypatch, late=0.1)
    made.spotify.held_back[VOLUME] = [0.5]
    await made.press("next", ("volume_set", {"volume_percent": 40}), gap=0.02)
    assert made.spotify.paths().count(VOLUME) == 1
    assert made.results()[-1]["ok"] is True
    assert made.broker.current_state.device_volume_percent == 40


async def test_only_the_last_volume_counts_beside_a_skip(monkeypatch):
    made = await bridge(monkeypatch, late=0.6)
    await made.press("next", *(("volume_set", {"volume_percent": volume}) for volume in (40, 45, 50)), gap=0.05)
    asked = [int(about["volume_percent"]) for _, path, about in made.spotify.asked if path == VOLUME]
    assert asked == sorted(set(asked)) and asked[-1] == 50
    assert made.broker.current_state.device_volume_percent == 50


async def test_a_volume_that_fails_beside_a_skip_is_sent_in_its_turn(monkeypatch):
    made = await bridge(monkeypatch, late=0.4)
    made.spotify.failures[VOLUME] = [502]
    await made.press("next", ("volume_set", {"volume_percent": 40}))
    assert made.spotify.volume == 40
    assert made.results()[-1]["ok"] is True


async def test_previous_can_start_the_same_song_again(monkeypatch):
    made = await bridge(monkeypatch, display=False)
    await made.press("previous")
    (result,) = made.results()
    assert (result["state_confirmed"], result["confirmation_reason"]) == (True, "track_restarted")
    assert result["observed_track_id"] == "a"


async def just_begun(monkeypatch, **spotify):
    made = await bridge(monkeypatch, **spotify)
    made.spotify.first_at = 0.5
    await made.start()
    return made


async def test_previous_with_no_song_before_it_starts_again(monkeypatch):
    monkeypatch.setattr(skips, "NOTHING_BEFORE_SECONDS", 0.2)
    made = await just_begun(monkeypatch, latency=0.01)
    await made.press("previous", "pause")
    assert [(result["request_id"], result["ok"]) for result in made.results()] == [("r1", True), ("r1", True), ("r2", True)]
    assert made.spotify.paths().count(PREVIOUS) == 1
    assert made.spotify.paths().count(PLAYER) < len(skips.CHECK_PAUSES)
    assert made.states()[-1][1:] == ("a", "b")
    assert not any(result.get("late") for result in made.results())


async def nothing_before(monkeypatch, **spotify):
    made = await bridge(monkeypatch, latency=0.01, **spotify)
    made.spotify.refuses_previous = True
    return made


@pytest.mark.parametrize("late", [0.0, 0.2])
async def test_a_refused_previous_starts_the_song_again(monkeypatch, late):
    made = await nothing_before(monkeypatch, late=late, display=False)
    await made.press("previous")
    (result,) = made.results()
    assert (result["ok"], result["state_confirmed"], result["confirmation_reason"]) == (True, True, "track_restarted")
    paths = made.spotify.paths()
    assert (paths.count(PREVIOUS), paths.count(SEEK), paths.count(PLAY)) == (1, 1, 0)
    assert [params["position_ms"] for _, path, params in made.spotify.asked if path == SEEK] == ["0"]
    assert made.broker.current_state.progress_ms < 1500
    assert made.broker.state_held is False


async def test_the_knob_hears_that_a_skip_ended_on_the_same_song(monkeypatch):
    made = await nothing_before(monkeypatch)
    await made.press("previous")
    early, last = made.results()
    assert (early["phase"], early["state_confirmed"]) == ("accepted", False)
    assert (last["request_id"], last["ok"], last["state_confirmed"]) == ("r1", True, True)
    assert last["confirmation_reason"] == "track_restarted"
    assert last["phase"] != "accepted"
    assert "late" not in last


async def test_no_previous_song_is_named_where_spotify_does_not_go_back(monkeypatch):
    made = await bridge(monkeypatch, latency=0.01)
    await made.press("next")
    assert made.broker.current_state.previous_track["id"] == "a"
    made.spotify.disallows = {"skipping_prev": True}
    await made.press("next")
    assert made.states()[-1][1] == "c"
    assert made.broker.current_state.previous_track is None
    made.spotify.disallows = {"resuming": True}
    await made.press("next")
    assert made.broker.current_state.previous_track["id"] == "c"


async def test_a_refused_previous_while_paused_plays_as_a_skip_does(monkeypatch):
    made = await bridge(monkeypatch, latency=0.01)
    made.spotify.refuses_previous = True
    await made.press("pause")
    await made.press("previous")
    assert all(result["ok"] for result in made.results())
    assert made.broker.current_state.is_playing is True
    assert made.spotify.paths().count(PLAY) == 1


async def test_a_song_started_again_is_not_shown_as_paused(monkeypatch):
    made = await bridge(monkeypatch, latency=0.01)
    made.spotify.refuses_previous = True
    await made.press("pause")
    made.spotify.older["is_playing"] = False  # For a moment Spotify does not say yet that it plays.
    asyncio.get_running_loop().call_later(0.15, made.spotify.older.clear)
    await made.press("previous")
    assert made.broker.current_state.is_playing is True
    assert all(result["ok"] for result in made.results())


@pytest.mark.parametrize("skip", ["next", "previous"])
async def test_a_skip_right_after_a_pause_shows_that_it_plays(monkeypatch, skip):
    made = await bridge(monkeypatch, latency=0.01)
    await made.press("next")
    await made.press("pause")
    await made.press(skip)
    assert made.broker.current_state.is_playing is True


async def test_a_previous_too_many_keeps_those_before_it(monkeypatch):
    made = await nothing_before(monkeypatch)
    await made.press("next")
    await made.press("previous", "previous", "previous")
    assert all(result["ok"] for result in made.results())
    assert made.states()[-1][1:] == ("a", "b")
    await made.press("previous", "next")
    assert all(result["ok"] for result in made.results())
    assert made.states()[-1][1:] == ("b", "c")


async def test_previous_fails_when_the_song_cannot_start_again_either(monkeypatch):
    made = await nothing_before(monkeypatch)
    made.spotify.failures[SEEK] = [403]
    await made.press("previous")
    assert [result["ok"] for result in made.results()] == [False]
    assert "/me/player/previous" in made.results()[0]["error"]
    assert made.broker.state_held is False


async def test_a_late_song_before_it_is_still_waited_for(monkeypatch):
    monkeypatch.setattr(skips, "NOTHING_BEFORE_SECONDS", 0.1)
    made = await bridge(monkeypatch, latency=0.01)
    await made.press("next")  # Now the one before is known.
    made.spotify.late = 0.5
    await made.press("previous")
    assert made.states()[-1][1:] == ("a", "b")
    assert made.broker.current_state.item_id == "a"


async def test_home_assistant_uses_the_same_way(monkeypatch):
    made = await bridge(monkeypatch)
    await asyncio.gather(*(
        made.broker.execute_command({"type": "next", "request_id": f"ha-{n}"}, result_topic="ha/command_result")
        for n in range(2)
    ))
    assert commands(made) == [NEXT, NEXT]
    results = [m for _, topic, m in made.mqtt.sent if topic == "command_result"]
    assert [result["ok"] for result in results] == [True, True]
    assert json.dumps(results).count("another_skip_follows") == 1
    assert runtime.broker.current_state.item_id == "c"


@pytest.mark.parametrize(
    "position, age, after, expected",
    [
        (30_000, 0, song("a", progress=200), (True, "track_changed")),
        (30_000, 0, song("b", progress=200), (True, "track_restarted")),
        # The last read was at 1 s, but by the time of the question the song is at 5 s.
        (1000, 4, song("b", progress=300), (True, "track_restarted")),
        (1000, 4, song("b", progress=5100), (False, "track_unchanged")),
    ],
)
def test_a_step_back_is_told_from_a_new_start(position, age, after, expected):
    burst = skips.Burst(song("b", "c", progress=position), 100.0, ["previous"])
    assert burst.judge(after, None, 100.0 + age) == expected


@pytest.mark.parametrize("progress, expected", [(900, True), (4000, True), (9000, False), (None, False)])
def test_the_same_song_that_can_have_begun_with_the_skip(progress, expected):
    burst = skips.Burst(song("a", "b", progress=800), 100.0, ["previous"], sent_at=100.0)
    assert burst.may_have_started_again(song("a", progress=progress), 103.0) is expected
    assert burst.may_have_started_again(song("c", progress=progress), 103.0) is False


def test_songs_on_the_way_are_told_from_the_last_one():
    before = song("a", "b", progress=1000)
    before.upcoming = [track("c")]
    two = skips.Burst(before, 100.0, ["next", "next"])
    assert two.judge(song("b"), "b", 101.0) == (False, "track_on_the_way")
    assert two.judge(song("c"), None, 101.0) == (True, "track_changed")
    # Beyond the known list, a song counts when two answers in a row name it.
    four = skips.Burst(before, 100.0, ["next"] * 4)
    assert four.judge(song("d"), "c", 101.0) == (False, "track_not_settled")
    assert four.judge(song("e"), "e", 101.0) == (True, "track_changed")


# The way back after several quick skips


def around(made):
    state = made.broker.current_state
    return tuple(found and found["id"] for found in (state.previous_track, state.next_track)), state.item_id


async def walk(made, *bursts):
    """After each burst: the song, the one before it and the one after it."""
    seen = []
    for burst in bursts:
        await made.press(*[{"n": "next", "p": "previous"}[step] for step in burst])
        (before, after), playing = around(made)
        seen.append(f"{before or '-'}{playing}{after or '-'}")
    return seen


@pytest.mark.parametrize(
    "bursts, seen",
    [
        (["n", "nnn", "p"], ["abc", "def", "cde"]),
        (["n", "nnn", "pp"], ["abc", "def", "bcd"]),
        (["n", "nnn", "ppp"], ["abc", "def", "abc"]),
        (["nnn", "pp", "nn", "ppp"], ["cde", "abc", "cde", "-ab"]),
        (["nnn", "p", "p", "p"], ["cde", "bcd", "abc", "-ab"]),
        (["nnnn", "pppp"], ["def", "-ab"]),
        (["nnnnn", "ppp"], ["efg", "bcd"]),
        (["nnp", "n", "p"], ["abc", "bcd", "abc"]),
        (["nnn", "ppn", "pnn"], ["cde", "bcd", "cde"]),
        (["nn", "pn", "npp"], ["bcd", "bcd", "abc"]),
    ],
)
async def test_the_way_back(monkeypatch, bursts, seen):
    made = await bridge(monkeypatch, latency=0.01, late=0.03)
    assert await walk(made, *bursts) == seen


async def test_a_song_that_has_played_before_can_be_the_target(monkeypatch):
    """The list was played once already, so that the songs ahead are known as past ones as well."""
    made = await bridge(monkeypatch, latency=0.01, songs=list("eabcdefgh"))
    assert await walk(made, "n", "n", "nnn", "pp") == ["eab", "abc", "def", "bcd"]


def edition(name, title, *more_artists):
    return track(name) | {"name": title, "artists": [{"name": artist} for artist in ("Artist", *more_artists)]}


async def test_other_editions_with_other_names(monkeypatch):
    """The queue names "Song", and "Song (feat. X)" plays."""
    plays = {name: edition(name.upper(), f"Song {name} (feat. Somebody)", "Somebody") for name in "bce"}
    made = await bridge(monkeypatch, latency=0.01, plays=plays)
    assert await walk(made, "n", "nnn", "pp", "p") == ["aBc", "dEf", "BCd", "aBc"]


async def test_more_skips_than_known_songs_show_no_wrong_previous_song(monkeypatch):
    made = await bridge(monkeypatch, latency=0.01)
    assert await walk(made, "n" * 7, "n") == ["-hi", "hij"]


async def test_a_speaker_that_starts_the_song_again_first(monkeypatch):
    made = await bridge(monkeypatch, latency=0.01, restarts=True)
    await walk(made, "nnn")
    made.spotify.moves[-1] = (made.spotify.moves[-1][0] - 5, 3)
    assert await walk(made, "pp", "p") == ["bcd", "abc"]


async def test_after_a_refused_last_skip_the_way_back_is_known(monkeypatch):
    made = await bridge(monkeypatch, latency=0.01, songs=list("cabcdef"))
    await walk(made, "n")
    real = made.spotify.act
    monkeypatch.setattr(
        made.spotify, "act",
        lambda path, request: httpx.Response(403, json={})
        if path == NEXT and made.spotify.paths().count(NEXT) == 4 else real(path, request),
    )
    assert await walk(made, "nnn", "p") == ["bcd", "abc"]
