"""Podcasts, advertisements and everything else that plays and is no song."""

import httpx
import pytest

from app import knob_state, skips
from app.broker import StatePoller
from app.context_starts import ContextStarts
from app.cover_pictures import state_covers, upcoming_covers
from app.editions import same_recording
from app.spotify import compact_track_preview, compact_tracks, normalize_playback
from slow_spotify import Bridge, SlowSpotify
from test_play_history import LIST, image, track

SHOW = "spotify:show:talks"


def episode(name, *, own_image=True, title=None):
    """As Spotify sends it."""
    return {
        "type": "episode",
        "id": name,
        "uri": f"spotify:episode:{name}",
        "name": title or f"Episode {name}",
        "description": "words " * 500,
        "html_description": "<p>words</p> " * 500,
        "images": [{"url": f"https://i.scdn.co/image/{image('episode ' + name)}"}] if own_image else [],
        "show": {
            "type": "show", "id": "talks", "uri": SHOW, "name": "The Talks", "publisher": "Somebody",
            "description": "words " * 500, "images": [{"url": f"https://i.scdn.co/image/{image('show')}"}],
        },
        "duration_ms": 5_400_000,
    }


class Spotify(SlowSpotify):
    """Songs with small letters, episodes with capital ones. `nothing` is what the player names instead of an item."""

    def __init__(self, songs="aBcDe", **options):
        super().__init__(latency=0.0, songs=list(songs), **options)
        self.plays = {name: episode(name) for name in songs if name.isupper()}
        self.queued = dict(self.plays)
        self.nothing = None

    def act(self, path, request):
        answer = super().act(path, request)
        if path == "/me/player":
            state = answer.json()
            if self.nothing is not None or (state["item"]["type"] == "episode" and "episode" not in request.url.params.get("additional_types", "")):
                state |= {"item": None, "currently_playing_type": self.nothing or "episode"}
            return httpx.Response(200, json=state)
        return answer


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setattr(knob_state, "_status_sent", None)

    async def start(songs="aBcDe"):
        made = Bridge(monkeypatch, Spotify(songs))
        made.poller = StatePoller(lambda: knob_state.regular_look(made.client), made.broker, 5)
        made.broker.set_edition_lookup(made.client.playable_track, allowed=made.client.may_ask_extras)
        await made.broker.publish_if_changed(await made.client.current_playback())
        await settle(made)
        return made

    return start


async def settle(made):
    while made.broker._background_tasks:
        await next(iter(made.broker._background_tasks))


def last(made, topic="state"):
    return [message for _, name, message in made.mqtt.sent if name == topic][-1]


def asked_hearts(made):
    return [song for _, path, params in made.spotify.asked if path == "/me/tracks/contains" for song in params["ids"].split(",")]


async def test_an_episode_has_the_fields_of_a_song(make):
    made = await make("Bcd")
    state, control = last(made), last(made, "control_state")
    assert state["track"]["title"] == control["title"] == "Episode B"
    assert state["track"]["artists"] == ["The Talks"]
    assert state["track"]["artist_text"] == control["artist_text"] == state["track"]["album"] == "The Talks"
    assert (state["track"]["id"], state["track"]["uri"]) == ("B", "spotify:episode:B")
    assert (state["duration_ms"], state["is_playing"]) == (5_400_000, True)
    assert state["progress_ms"] >= 30_000
    assert state["art"]["id"] == image("episode B")
    assert state["track"]["saved"] is control["track_saved"] is None
    assert state["next_track"]["id"] == "c"


async def test_a_message_does_not_carry_the_descriptions(make):
    made = await make("Bcd")
    raw = made.broker.current_state.raw["item"]
    assert raw["name"] == "Episode B" and raw["show"]["name"] == "The Talks"
    assert "words" not in str(last(made, "playback"))


@pytest.mark.parametrize(
    ("change", "expected"),
    [({}, "episode B"), ({"images": []}, "show"), ({"images": None}, "show"), ({"images": [], "show": None}, None)],
)
def test_the_picture_is_that_of_the_episode_or_else_of_the_show(change, expected):
    state = normalize_playback({"is_playing": True, "item": episode("B") | change})
    assert state.album_art_id == (expected and image(expected))
    assert compact_track_preview(episode("B") | change)["album_art_id"] == state.album_art_id


async def test_the_pictures_are_made_for_episodes_all_the_same(make):
    made = await make("aBcD")
    await made.press("next")
    covers = state_covers(made.broker.current_state)
    assert {place: cover[0] for place, cover in covers.items()} == {
        "current": image("episode B"), "next": image("c"), "previous": image("a"),
    }
    assert [cover[0] for cover in upcoming_covers(made.broker.current_state)] == [image("episode D")]


@pytest.mark.parametrize(
    ("kind", "words"),
    [("ad", "Advertisement"), ("episode", "Podcast"), ("track", "Unknown song"), ("unknown", "Unknown audio"), ("new", "Unknown audio")],
)
async def test_something_without_a_name_still_plays(make, kind, words):
    made = await make("abcde")
    await made.press("next")
    made.spotify.nothing = kind
    await made.poller.poll_once()
    state, control = last(made), last(made, "control_state")
    assert (state["is_playing"], control["playing"]) == (True, True)
    assert state["track"]["title"] == control["title"] == words
    assert (state["track"]["id"], state["track"]["artists"], state["art"]) == (None, [], None)
    # The queue and the history belong to the song before it.
    assert (state["next_track"], state["previous_track"], state["upcoming"]) == (None, None, [])
    made.spotify.asked.clear()
    await made.poller.poll_once()
    assert asked_hearts(made) == []
    made.spotify.nothing = None
    await made.poller.poll_once()
    state = last(made)
    assert [state[place]["id"] for place in ("previous_track", "track", "next_track")] == ["a", "b", "c"]


def test_nothing_that_is_paused_has_no_name():
    state = normalize_playback({"is_playing": False, "item": None, "currently_playing_type": "unknown"})
    assert (state.title, state.is_playing) == (None, False)


def test_a_file_of_the_user_without_a_name_has_it_in_its_address():
    uri = "spotify:local:Some+One:An+Album:My%20Own+Song:215"
    state = normalize_playback({"is_playing": True, "item": {"type": "track", "id": None, "uri": uri, "name": ""}})
    assert (state.title, state.item_uri) == ("My Own Song", uri)
    bare = normalize_playback({"is_playing": True, "item": {"type": "track", "name": None}, "currently_playing_type": "track"})
    assert bare.title == "Unknown song"


async def test_spotify_is_never_asked_for_the_heart_of_an_episode(make):
    made = await make("aBcDe")
    for command in ("next", "next", "next", "previous"):
        await made.press(command)
        await made.poller.poll_once()
    assert set(asked_hearts(made)) == {"a", "c", "e"}
    # Nor for another edition of it.
    assert {path for _, path, _ in made.spotify.asked if path.startswith("/tracks/")} <= {"/tracks/a", "/tracks/c", "/tracks/e"}


async def test_only_episodes_need_no_request_for_hearts(make):
    made = await make("ABC")
    for _ in range(3):
        await made.poller.poll_once()
    assert asked_hearts(made) == []


async def test_songs_beside_an_episode_have_their_heart_and_are_not_asked_at_every_poll(make):
    made = await make("Bcd")
    made.spotify.liked.add("c")
    made.spotify.asked.clear()
    made.broker.hearts._known.clear()
    made.broker.hearts._asked.clear()
    for _ in range(4):
        await made.poller.poll_once()
    assert asked_hearts(made).count("c") == 1
    assert last(made)["next_track"]["saved"] is True
    assert last(made)["track"]["saved"] is None


@pytest.mark.parametrize("command", ["save_current_track", "unsave_current_track"])
@pytest.mark.parametrize("fields", [{}, {"track_id": "B"}, {"track_uri": "spotify:episode:B"}])
async def test_a_like_of_an_episode_is_refused(make, command, fields):
    made = await make("Bcd")
    made.spotify.asked.clear()
    await made.press((command, fields))
    result = made.results()[-1]
    assert (result["ok"], result["error_envelope"]["code"]) == (False, "not_allowed")
    assert result["latency_ms"] < 100
    assert made.spotify.paths() == []
    assert last(made)["track"]["saved"] is None


async def test_a_like_of_an_episode_that_is_not_the_playing_song_is_refused_too(make):
    made = await make("aBc")
    made.spotify.asked.clear()
    await made.press(("save_current_track", {"track_uri": "spotify:episode:X"}), ("save_current_track", {"track_id": "B"}))
    assert [result["error_envelope"]["code"] for result in made.results()] == ["not_allowed"] * 2
    assert made.spotify.liked == set()
    await made.press("save_current_track")
    assert made.spotify.liked == {"a"}


async def test_a_song_can_be_liked_while_an_episode_plays(make):
    made = await make("Bcd")
    await made.press(("save_current_track", {"track_uri": "spotify:track:c"}))
    assert made.results()[-1]["ok"] is True
    assert made.spotify.liked == {"c"}


async def test_a_like_of_an_advertisement_is_refused(make):
    made = await make("abc")
    made.spotify.nothing = "ad"
    await made.poller.poll_once()
    await made.press("save_current_track")
    assert made.results()[-1]["error_envelope"]["code"] == "not_allowed"
    assert made.spotify.liked == set()


async def test_skips_go_over_songs_and_episodes(make):
    made = await make("aBcDe")
    seen = []
    for command in ("next", "next", "next", "previous", "previous"):
        await made.press(command)
        state = last(made)
        seen.append(tuple(state[place] and state[place]["id"] for place in ("previous_track", "track", "next_track")))
        assert made.results()[-1]["ok"] is True
    assert seen == [("a", "B", "c"), ("B", "c", "D"), ("c", "D", "e"), ("B", "c", "D"), ("a", "B", "c")]


async def test_quick_skips_end_at_the_right_episode(make):
    made = await make("aBcDe")
    await made.press("next", "next", "next")
    state = last(made)
    assert [state[place]["id"] for place in ("previous_track", "track", "next_track")] == ["c", "D", "e"]


async def test_a_skip_looks_again_when_the_player_names_nothing_for_a_moment(make, monkeypatch):
    monkeypatch.setattr(skips, "CHECK_PAUSES", (0.0, 0.01, 0.01, 0.01))
    made = await make("abc")
    real, looks = made.spotify.act, []

    def act(path, request):
        if path == "/me/player":
            looks.append(path)
            made.spotify.nothing = "unknown" if len(looks) == 1 else None
        return real(path, request)

    made.spotify.act = act
    await made.press("next")
    assert [message["track"]["title"] for _, topic, message in made.mqtt.sent if topic == "state"][1:] == ["Song b"]


@pytest.mark.parametrize(("kind", "looks"), [("ad", 1), ("unknown", skips.NAMELESS_LOOKS)])
async def test_a_skip_to_something_without_a_name_ends(make, monkeypatch, kind, looks):
    monkeypatch.setattr(skips, "CHECK_PAUSES", (0.0, 0.01, 0.01, 0.01, 0.01))
    made = await make("abc")
    made.spotify.asked.clear()
    made.spotify.nothing = kind
    await made.press("next")
    assert made.results()[-1]["ok"] is True
    assert made.spotify.paths().count("/me/player") == looks


def test_episodes_with_the_same_name_are_different_ones():
    one, other = (compact_track_preview(episode(name, title="The News")) for name in "AB")
    assert not same_recording(one, other) and same_recording(one, dict(one))


async def test_the_daily_news_goes_on_to_the_next_day(make):
    made = await make("ABC")
    for name in "ABC":
        made.spotify.plays[name] = made.spotify.queued[name] = episode(name, title="The News")
    await made.broker.look(made.client.current_playback, force=True)
    assert [track["id"] for track in (last(made)["next_track"], *last(made)["upcoming"])] == ["B", "C"]
    await made.press("next")
    assert (last(made)["previous_track"]["id"], last(made)["track"]["id"]) == ("A", "B")


async def test_what_is_kept_over_a_restart_can_hold_episodes(make):
    starts = ContextStarts()
    first = normalize_playback({"is_playing": True, "item": episode("A"), "context": {"type": "playlist", "uri": LIST}})
    first.next_track = compact_track_preview(track("b"))
    starts.played(first)
    again = ContextStarts()
    again.restore(starts.remember(1000.0), 1000.0)
    assert [song["uri"] for song in again.songs(LIST)] == ["spotify:episode:A"]
    made = await make("aBc")
    await made.press("next")
    await settle(made)
    assert all(not song.isupper() for song in made.broker.editions.remember(0.0))


def test_an_advertisement_is_not_the_first_song_of_a_list():
    starts = ContextStarts()
    starts.played(normalize_playback(
        {"is_playing": True, "item": None, "currently_playing_type": "ad", "context": {"type": "playlist", "uri": LIST}}
    ))
    assert starts.songs(LIST) == []


def test_the_list_of_a_playlist_names_its_episodes():
    songs_form = {"type": "episode", "id": "C", "name": "Old form", "artists": [{"name": "A Show"}], "album": {"name": "A Show"}}
    page = compact_tracks({"items": [{"track": track("a")}, {"track": episode("B")}, {"track": songs_form}]})
    assert [(item.title, item.subtitle) for item in page.items] == [
        ("Song a", "Artist"), ("Episode B", "The Talks"), ("Old form", "A Show"),
    ]
    assert page.items[1].image_url.endswith(image("episode B"))
