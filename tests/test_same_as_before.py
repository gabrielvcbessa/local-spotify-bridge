"""Ordinary songs give the same requests and messages as before podcasts were understood.

The expected values were made with the version before (205d5ec), by running this file there.
"""

import hashlib
import json

from app import knob_state, runtime
from app.broker import StatePoller
from app.context_cache import PlaylistNameCache
from slow_spotify import Bridge, SlowSpotify

CHANGES_WITH_TIME = {
    "progress_ms", "updated_at_ms", "updated_at", "payload_hash", "playback_hash", "latency_ms", "received_at", "completed_at",
    "convergence_ms", "last_update_at", "checked_at", "timestamp_ms", "version", "state_version", "published_version", "sent_at_ms",
    "last_playback_check_at_ms", "next_check_at_ms", "build", "hash",
}
# The requests for each step.
REQUESTS = {
    "start": {"/me/player": 1, "/me/player/queue": 1, "/me/tracks/contains": 1},
    "polls": {"/me/player": 3, "/me/playlists": 1, "/me/tracks/contains": 1},
    "next": {"/me/player": 1, "/me/player/next": 1, "/me/player/queue": 1, "/me/tracks/contains": 1},
    "previous": {"/me/player": 1, "/me/player/previous": 1, "/me/player/queue": 1, "/me/tracks/contains": 1},
    "like": {"/me/tracks": 1},
}
# How many messages of the topics below, and a hash of them. A change of a message that is meant changes these.
MESSAGES = {
    "start": (3, "78ed4841c93f3010"),
    "polls": (2, "0c056346922e8b87"),
    "next": (4, "ad100b0bee1ae327"),
    "previous": (4, "97ba1d1f91eb380b"),
    "like": (3, "6f19f7e5bbe64b31"),
}


def steady(value):
    if isinstance(value, dict):
        return {key: steady(entry) for key, entry in value.items() if key not in CHANGES_WITH_TIME}
    return [steady(entry) for entry in value] if isinstance(value, list) else value


async def test_songs_are_as_before(monkeypatch):
    made = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    monkeypatch.setattr(knob_state, "_status_sent", None)
    monkeypatch.setattr(runtime, "playlist_name_cache", PlaylistNameCache())
    poller = StatePoller(lambda: knob_state.regular_look(made.client), made.broker, 5)
    requests, messages = {}, {}

    def note(step):
        paths = [path for _, path, _ in made.spotify.asked if path.startswith("/me/")]
        requests[step] = {path: paths.count(path) for path in sorted(set(paths))}
        sent = [(topic, steady(message)) for _, topic, message in made.mqtt.sent if topic in ("state", "control_state", "command_result", "scene")]
        text = json.dumps(sent, sort_keys=True)
        messages[step] = (len(sent), hashlib.sha256(text.encode()).hexdigest()[:16])
        made.spotify.asked.clear()
        made.mqtt.sent.clear()

    await made.broker.publish_if_changed(await made.client.current_playback())
    note("start")
    for _ in range(3):
        await poller.poll_once()
    note("polls")

    async def no_check(*_):
        return None

    monkeypatch.setattr("app.command_flow.check_like", no_check)
    for step, command in (("next", "next"), ("previous", "previous"), ("like", "save_current_track")):
        await made.press(command)
        note(step)
    assert requests == REQUESTS
    assert messages == MESSAGES
