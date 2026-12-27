"""The way back: which song the knob may show as the previous one."""

import asyncio
import hashlib
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import command_flow, runtime
from app.broker import ConnectionBroker
from app.config import Settings
from app.cover_pictures import state_covers
from app.models import PlaybackSnapshot
from app.spotify import SpotifyClient, compact_track_preview, normalize_playback

LIST = "spotify:playlist:one"


def image(name):
    return hashlib.sha1(name.encode()).hexdigest()


def track(name):
    """As Spotify sends it."""
    return {
        "type": "track",
        "id": name,
        "uri": f"spotify:track:{name}",
        "name": f"Song {name}",
        "artists": [{"name": "Artist"}],
        "album": {
            "name": f"Album {name}",
            "uri": f"spotify:album:{name}",
            "images": [{"url": f"https://i.scdn.co/image/{image(name)}"}],
        },
        "duration_ms": 180_000,
    }


def song(name, following=None, *, context=LIST, progress=30_000, shuffle=False):
    state = normalize_playback(
        {
            "is_playing": True,
            "progress_ms": progress,
            "item": track(name),
            "shuffle_state": shuffle,
            "context": {"type": "playlist", "uri": context} if context else None,
        }
    )
    state.next_track = compact_track_preview(track(following)) if following else None
    return state


@pytest.fixture
def broker():
    return ConnectionBroker(Settings(_env_file=None))


@pytest.fixture
def play(broker):
    async def run(*songs, **options):
        for state in songs:
            await broker.publish_if_changed(state if state is None else song(*state.split(">"), **options))
        return around(broker)

    return run


def around(broker):
    state = broker.current_state
    if state is None:
        return None
    return tuple(track and track["id"] for track in (state.previous_track, state.next_track))


async def test_next_next_back_back_next(play, broker):
    assert await play("a>b") == (None, "b")
    broker.mark_forward_transition_expected()
    assert await play("b>c") == ("a", "c")
    broker.mark_forward_transition_expected()
    assert await play("c>d") == ("b", "d")
    broker.mark_back_transition_expected()
    assert await play("b>c") == ("a", "c")
    broker.mark_back_transition_expected()
    assert await play("a>b") == (None, "b")
    broker.mark_forward_transition_expected()
    assert await play("b>c") == ("a", "c")
    assert state_covers(broker.current_state)["previous"][0] == image("a")


@pytest.mark.parametrize("shuffle", [False, True])
async def test_the_phone_gives_no_hint(play, shuffle):
    """With shuffle the order is another one, but it is as fixed as without."""
    assert await play("a>k", "k>c", "c>x", shuffle=shuffle) == ("k", "x")
    assert await play("k>c", shuffle=shuffle) == ("a", "c")
    assert await play("c>x", "x>y", shuffle=shuffle) == ("c", "y")


async def test_a_natural_end_is_a_step_forward(play):
    await play("a>b")
    await play("a>b", progress=179_000)
    assert await play("b", progress=500) == ("a", None)


async def test_the_song_just_left_comes_next_until_the_queue_tells(play):
    await play("a>b", "b>c", "c>d")
    assert await play("b") == ("a", "c")
    assert await play("a") == (None, "b")
    # The queue is right, also when somebody put another song into it.
    assert await play("a>q") == (None, "q")
    assert await play("q") == ("a", None)


async def test_the_next_song_after_a_step_back_has_its_usual_form(play, broker):
    await play("a>b", "b>c")
    await play("a")
    assert set(broker.current_state.next_track) == set(song("x", "b").next_track)
    assert broker.current_state.next_track == song("x", "b").next_track


async def test_no_next_song_when_preloading_is_off():
    broker = ConnectionBroker(Settings(_env_file=None, SPOTIFY_PRELOAD_NEXT_ENABLED="false"))
    for name in "aba":
        await broker.publish_if_changed(song(name))
    assert around(broker) == (None, None)


async def test_two_steps_back_between_two_reads(play):
    await play("a>b", "b>c", "c>d", "d>e")
    assert await play("b") == ("a", "c")
    assert await play("c") == ("b", "d")


async def test_a_song_picked_in_the_same_list_keeps_the_old_one(play, broker):
    assert await play("a>b", "b>c", "k>l") == ("b", "l")
    # Spotify may know better. Then nothing that was guessed stays.
    broker.mark_back_transition_expected()
    assert await play("j>k") == (None, "k")
    assert await play("k>l", "j>k") == (None, "k")


async def test_a_new_list_starts_anew(play):
    await play("a>b", "b>c")
    assert await play("c>d", context="spotify:playlist:two") == (None, "d")
    assert await play("d>e", context="spotify:playlist:two") == ("c", "e")
    # The same song from another list.
    assert await play("d>x", context=LIST) == (None, "x")


async def test_single_songs_without_a_list(play):
    assert await play("a>b", "b>c", context=None) == ("a", "c")
    assert await play("a>b", context=None) == (None, "b")
    assert await play("z>y", context=None) == (None, "y")


async def test_a_list_of_two_songs_never_names_the_current_one(play, broker):
    for name in ("a>b", "b>a", "a>b", "b>a"):
        previous, _ = await play(name)
        assert previous != name[0]
    assert previous == "a"
    broker.mark_back_transition_expected()
    assert await play("a>b") == ("b", "b")


async def test_a_late_answer_of_spotify_does_no_harm(play):
    """After a skip, a read can still give the old song."""
    await play("a>b", "b>c", "a>b", "b>c")
    assert await play("c>d", "b>c", "c>d") == ("b", "d")


async def test_an_open_back_command_that_restarted_the_song_changes_nothing(play, broker):
    await play("a>b", "b>c")
    broker.mark_back_transition_expected()
    assert await play("b>c", progress=300) == ("a", "c")
    assert await play("c>d") == ("b", "d")


async def test_silence_an_advertisement_and_a_missing_list_keep_the_history(play, broker):
    await play("a>b", "b>c")
    await play(None)
    assert broker.current_state is None
    assert await play("b>c") == ("a", "c")
    await broker.publish_if_changed(PlaybackSnapshot(is_playing=True))
    assert await play("b>c", context=None) == ("a", "c")
    assert await play("c>d") == ("b", "d")


async def test_the_history_has_an_end(play):
    names = [f"s{number}" for number in range(40)]
    await play(*names)
    seen = []
    for name in reversed(names[-22:-1]):
        seen.append((await play(name))[0])
    assert seen[:3] == ["s37", "s36", "s35"]
    assert seen[19] is None


# After a restart


def recent(*names, context=LIST, minutes=4, first=1):
    now = datetime.now(UTC)
    return [
        {
            "track": track(name),
            "context": {"type": "playlist", "uri": context},
            "played_at": (now - timedelta(minutes=first + minutes * place)).isoformat().replace("+00:00", "Z"),
        }
        for place, name in enumerate(names)
    ]


@pytest.fixture
def restarted(broker):
    """The bridge with Spotify's list of recently played songs, newest first."""
    requests = []

    def use(items, status=200):
        def answer(request):
            requests.append(request.url.path)
            return httpx.Response(status, json={"items": items})

        client = SpotifyClient(
            Settings(_env_file=None, SPOTIFY_CLIENT_ID="i", SPOTIFY_CLIENT_SECRET="s", SPOTIFY_REFRESH_TOKEN="r")
        )

        async def token(*_args, **_options):
            return "t"

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        client._token = token
        broker.set_older_tracks_loader(client.older_tracks)
        return requests

    return use


async def settle(broker):
    await asyncio.gather(*broker._background_tasks)


async def test_after_a_restart_the_recent_songs_fill_the_history_once(play, broker, restarted):
    requests = restarted(recent("d", "c", "b") + recent("z", context="spotify:playlist:two", first=13))
    version = broker.version
    assert await play("d>e") == (None, "e")
    await settle(broker)
    assert around(broker) == ("c", "e")
    assert broker.version == version + 2
    # The same fields as for a song that the bridge saw itself.
    loaded = broker.current_state.previous_track
    assert await play("c>d") == ("b", "d")
    assert await play("d>e") == ("c", "e")
    assert broker.current_state.previous_track == loaded
    await play("x>y", context="spotify:playlist:two")
    await settle(broker)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "items",
    [
        [],
        recent("c", context="spotify:playlist:two"),
        recent("c", first=200),
        [{"track": track("c"), "context": None, "played_at": None}],
        ["odd"],
    ],
)
async def test_recent_songs_of_another_session_do_not_count(play, broker, restarted, items):
    restarted(items)
    await play("d>e")
    await settle(broker)
    assert around(broker) == (None, "e")


async def test_a_refusal_by_spotify_is_no_fault(play, broker, restarted):
    requests = restarted([], status=403)
    await play("d>e")
    await settle(broker)
    assert (around(broker), broker.last_spotify_error, len(requests)) == ((None, "e"), None, 1)


async def test_recent_songs_go_below_what_happened_meanwhile(play, broker, restarted):
    restarted(recent("c", "b"))
    await broker.publish_if_changed(song("d", "e"))
    await broker.publish_if_changed(song("e", "f"))
    await settle(broker)
    assert around(broker) == ("d", "f")
    assert await play("d>e") == ("c", "e")


async def test_recent_songs_come_too_late_for_a_new_list(play, broker, restarted):
    restarted(recent("c", "b"))
    await broker.publish_if_changed(song("d", "e"))
    await broker.publish_if_changed(song("x", "y", context="spotify:playlist:two"))
    await settle(broker)
    assert around(broker) == (None, "y")


# The queue of Spotify can still belong to the song before


@pytest.mark.parametrize(
    "playing, queue, expected",
    [
        ("b", ["c", "d"], "c"),
        ("a", ["b", "c"], "c"),
        ("c", ["d"], None),
        (None, ["c"], "c"),
    ],
)
async def test_a_late_queue_counts_only_as_far_as_it_fits(playing, queue, expected):
    client = SpotifyClient(Settings(_env_file=None))

    async def answer():
        return {"currently_playing": track(playing) if playing else None, "queue": [track(name) for name in queue]}

    client.queue = answer
    found = next(iter(await client.queue_tracks(song("b"))), None)
    assert (found and found["id"]) == expected


# What a "previous" command did


@pytest.mark.parametrize(
    "before, age, after, reason",
    [
        ("b", 0, song("a", progress=200), "track_changed"),
        ("b", 0, song("b", progress=200), "track_restarted"),
        # The last read was at 1 s, but by now the song is at 5 s.
        ("early", 4, song("b", progress=300), "track_restarted"),
        ("early", 4, song("b", progress=5100), "track_unchanged"),
    ],
)
async def test_the_result_tells_a_step_back_from_a_new_start(monkeypatch, before, age, after, reason):
    state = song("b", "c", progress=1000 if before == "early" else 30_000)

    async def refresh(_client):
        runtime.broker.current_state = after
        return True

    monkeypatch.setattr(runtime.broker, "current_state", state)
    monkeypatch.setattr(command_flow.knob_state, "refresh_after_successful_command", refresh)
    result = await command_flow.refresh_until_command_converged(
        None,
        command_type="previous",
        command={},
        before=command_flow.played_on(state, time.monotonic() - age),
        expected_playing=True,
        follow_up_delays=(),
    )
    assert result["confirmation_reason"] == reason
    assert result["state_confirmed"] is (reason != "track_unchanged")
    assert result["observed_track_id"] == after.item_id


async def test_a_slow_refresh_is_not_a_new_start(monkeypatch):
    """The position is read first. The song must not look late only because the other answers took long."""
    clock = [100.0]
    state = song("b", "c", progress=30_000)

    async def slow_refresh(_client):
        position = 30_000 + int((clock[0] - 100.0) * 1000)
        clock[0] += 2.5
        runtime.broker.current_state = song("b", "c", progress=position)
        return True

    monkeypatch.setattr(command_flow.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(runtime.broker, "current_state", state)
    monkeypatch.setattr(command_flow.knob_state, "refresh_after_successful_command", slow_refresh)
    result = await command_flow.refresh_until_command_converged(
        None, command_type="previous", command={}, before=state, expected_playing=True, follow_up_delays=()
    )
    assert (result["confirmation_reason"], result["state_confirmed"]) == ("track_unchanged", False)


def test_a_paused_song_does_not_move_on():
    state = song("b", progress=1000)
    assert command_flow.played_on(state, None) is state
    state.is_playing = False
    assert command_flow.played_on(state, 0.0) is state
