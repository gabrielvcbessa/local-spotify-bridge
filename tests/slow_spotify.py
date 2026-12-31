"""A Spotify that is slow and late, behind the real client, broker and command path."""

import asyncio
import json
import time

import httpx

from app import artwork, command_flow, device_targets, knob_state, library_payloads, runtime
from app.broker import ConnectionBroker
from app.config import Settings
from app.spotify import SpotifyClient
from app.store import TargetDevice
from test_play_history import LIST, track

SONGS = list("abcdefghijkl")
DEVICE = {
    "id": "speaker", "name": "Speaker", "is_active": True, "is_restricted": False, "supports_volume": True, "volume_percent": 30,
}


class SlowSpotify:
    """`latency` for each answer; a skip shows in the player `late` seconds after it was accepted, in the queue sooner."""

    def __init__(self, latency=0.03, late=0.0, songs=SONGS, plays=None, restarts=False, ends=(), repeat="off"):
        self.latency, self.late, self.songs = latency, late, songs
        self.asked, self.moves, self.failures = [], [(float("-inf"), 0)], {}
        # Per path: what the player says by then, this many seconds late. Per setting: what it says instead for a while.
        self.held_back, self.older = {}, {}
        # The edition that plays instead of the one in the queue.
        self.plays, self.queued = plays or {}, {}
        # Some speakers start the song again when it has played for more than three seconds.
        self.restarts = restarts
        # Spotify refuses "previous" at the first song when it knows of none before it.
        self.refuses_previous = False
        # The places in `songs` where the playlist ends. The queue stops there, also when the playlist repeats.
        self.ends, self.repeat, self.shuffle = ends, repeat, False
        self.smart_shuffle = None
        # What the player forbids now. None when it does not say.
        self.disallows = None
        self.volume, self.is_playing, self.liked = 30, True, set()
        # Where the first song was when all began, in seconds.
        self.first_at = 30
        self.started = time.monotonic()

    async def answer(self, request):
        path = request.url.path.removeprefix("/v1")
        self.asked.append((time.monotonic() - self.started, path, dict(request.url.params)))
        await asyncio.sleep(self.latency / 2)
        response = self.failures.get(path, []).pop(0) if self.failures.get(path) else None
        if response is None or response == "lost":
            result = self.act(path, request)
        else:
            result = httpx.Response(response, json={})
        await asyncio.sleep(self.latency / 2 + (self.held_back.get(path) or [0]).pop(0))
        if response == "lost":
            raise httpx.ReadTimeout("lost", request=request)
        return result

    def at(self, late):
        now = time.monotonic()
        return next(place for moved, place in reversed(self.moves) if moved + late <= now)

    def playing(self, place):
        return self.plays.get(self.songs[place]) or track(self.songs[place])

    def act(self, path, request):
        if path in ("/me/player/next", "/me/player/previous"):
            moved, place = self.moves[-1]
            if self.refuses_previous and path.endswith("previous") and place == 0:
                return httpx.Response(403, json={"error": {"status": 403, "message": "Player command failed: Restriction violated"}})
            if path.endswith("next"):
                place += 1
            elif not self.restarts or time.monotonic() - moved < 3:
                place -= 1
            self.moves.append((time.monotonic(), max(0, place)))
            self.is_playing = True
            return httpx.Response(204)
        if path == "/me/player/seek":
            self.moves.append((time.monotonic(), self.moves[-1][1]))
            return httpx.Response(204)
        if path == "/me/player/volume":
            self.volume = int(request.url.params["volume_percent"])
            return httpx.Response(204)
        if path in ("/me/player/pause", "/me/player/play"):
            self.is_playing = path.endswith("play")
            return httpx.Response(204)
        if path == "/me/tracks":
            for song in request.url.params["ids"].split(","):
                (self.liked.add if request.method == "PUT" else self.liked.discard)(song)
            return httpx.Response(200)
        if path == "/me/tracks/contains":
            liked = self.older.get("liked", self.liked)
            return httpx.Response(200, json=[song in liked for song in request.url.params["ids"].split(",")])
        if path == "/me/player/devices":
            return httpx.Response(200, json={"devices": [DEVICE]})
        if path == "/me/player":
            place = self.at(self.late)
            now = time.monotonic()
            moved = next(moved for moved, _ in reversed(self.moves) if moved + self.late <= now)
            progress = int((now - moved if moved > 0 else now - self.started + self.first_at) * 1000)
            return httpx.Response(200, json={
                "is_playing": self.older.get("is_playing", self.is_playing), "progress_ms": min(progress, 170_000), "item": self.playing(place),
                "device": DEVICE | {"volume_percent": self.older.get("volume", self.volume)}, "shuffle_state": self.shuffle, "repeat_state": self.repeat,
                "context": {"type": "playlist", "uri": LIST},
            } | ({} if self.smart_shuffle is None else {"smart_shuffle": self.smart_shuffle})
              | ({} if self.disallows is None else {"actions": {"disallows": self.disallows}}))
        if path == "/me/player/queue":
            place = self.at(self.late * 0.5)
            end = min((end for end in self.ends if end >= place), default=len(self.songs))
            following = [self.queued.get(name) or track(name) for name in self.songs[place + 1 : end + 1]]
            return httpx.Response(200, json={"currently_playing": self.playing(place), "queue": following})
        if path.startswith("/tracks/"):
            return httpx.Response(200, json=track(path.rsplit("/", 1)[-1]))
        return httpx.Response(200, json=[False])

    def paths(self):
        """Without the playlist names and pictures that the bridge looks up once in the background."""
        return [path for _, path, _ in self.asked if path.startswith("/me/")]


class Mqtt:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((time.monotonic(), topic.rsplit("/", 1)[-1], json.loads(payload) if payload else None))


class Bridge:
    """As it runs, with the knob's display on and a stored speaker."""

    def __init__(self, monkeypatch, spotify, *, display=True, target=True):
        self.spotify, self.mqtt, self.presses = spotify, Mqtt(), 0
        settings = Settings(
            _env_file=None, MQTT_ENABLED=True, SPOTIFY_CLIENT_ID="i", SPOTIFY_CLIENT_SECRET="s", SPOTIFY_REFRESH_TOKEN="r"
        )
        self.client = SpotifyClient(settings, http=httpx.AsyncClient(transport=httpx.MockTransport(spotify.answer)))
        self.client._access_token, self.client._token_expires_at = "t", float("inf")
        self.broker = ConnectionBroker(settings)
        monkeypatch.setattr(runtime, "broker", self.broker)
        monkeypatch.setattr(runtime, "spotify", self.client)
        monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="speaker") if target else None)
        monkeypatch.setattr(artwork, "schedule_mqtt_art_publish", lambda *_: None)
        monkeypatch.setattr(device_targets, "cached_devices", [DEVICE])
        monkeypatch.setattr(library_payloads, "playlist_uris", [])
        self.client.as_announced = self.broker.editions.as_announced
        self.client.hearts = self.broker.hearts
        self.broker.set_edition_lookup(self.client.playable_track, allowed=self.client.may_ask_extras)
        self.broker.set_mqtt_command_handler(command_flow.handle_mqtt_command)
        self.broker.set_mqtt_snapshot_factory(knob_state.mqtt_knob_snapshot)
        self.broker._mqtt_client = self.mqtt
        monkeypatch.setattr(command_flow, "HOLD_SECONDS", 0.0)  # `press` waits for the look after a held volume.
        self.broker.last_mqtt_availability = {"online": True} | ({"display": "active"} if display else {})

    async def start(self):
        await self.broker.publish_if_changed(await self.client.current_playback())
        await asyncio.gather(*self.broker._background_tasks)
        self.spotify.asked.clear()
        self.mqtt.sent.clear()
        self.started = time.monotonic()

    def send(self, command_type, request_id, **fields):
        payload = json.dumps({"type": command_type, "request_id": request_id} | fields)
        return asyncio.ensure_future(self.broker._handle_mqtt_message("rotary/knob/command", payload))

    async def press(self, *commands, gap=0.0):
        """Presses `gap` seconds apart. Waits until the last one is done."""
        work = []
        for number, command in enumerate(commands):
            if number:
                await asyncio.sleep(gap)
            self.presses += 1
            name, fields = command if isinstance(command, tuple) else (command, {})
            work.append(self.send(name, f"r{self.presses}", **fields))
        self.pressed = time.monotonic()
        await asyncio.gather(*work)
        await asyncio.gather(*self.broker._background_tasks)

    def states(self):
        """(seconds after the last press, song, next song) of each different `state` message."""
        found = []
        for at, topic, message in self.mqtt.sent:
            if topic == "state":
                state = (message["track"]["id"], message["next_track"] and message["next_track"]["id"])
                if not found or found[-1][1:] != state:
                    found.append((round(at - self.pressed, 2), *state))
        return found

    def shown(self, field):
        """Each different value of this field in the `control_state` messages."""
        values = [(message | message["device"])[field] for _, topic, message in self.mqtt.sent if topic == "control_state"]
        return [value for place, value in enumerate(values) if not place or value != values[place - 1]]

    def results(self, request_id=None):
        return [m for _, topic, m in self.mqtt.sent if topic == "command_result" and request_id in (None, m["request_id"])]

    def result_times(self):
        return [(m["request_id"], round(at - self.pressed, 2)) for at, topic, m in self.mqtt.sent if topic == "command_result"]
