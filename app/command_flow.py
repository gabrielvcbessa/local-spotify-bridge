"""Handling of knob requests and commands, up to the confirmation by Spotify."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from . import background, device_targets, knob_state, library_payloads, runtime, scene, skips
from .broker import FIELD_OF_COMMAND, SKIP_COMMANDS, SWITCHES
from .clock import clock_payload
from .editions import is_episode
from .errors import FAILED, NOT_ALLOWED, SPOTIFY_BUSY, CommandRefused, DeviceNotSafeForControl, StartOutcomeUnclear, blames_device, error_envelope
from .hearts import MOST_IDS
from .late_volume import HOLD_SECONDS
from .models import PlaybackSnapshot
from .mqtt_commands import mqtt_command_policy, play_library_item_body, playback_body_from_mqtt
from .play_history import playback_context
from .recent_playlists import playing_playlist
from .spotify import SpotifyClient, SpotifyPaused, patience
from .store import TargetDevice


PLAY_ON_DEVICE_SETTLE_SECONDS = 0.4
# While the old music is paused, everything together has this long. The last part is for the way back.
MOVE_LIMIT_SECONDS = 10.0
BRING_BACK_SECONDS = 3.0
# A rate limit can make a read wait for long. Then the player counts as unreadable.
READ_LIMIT_SECONDS = 1.2
WATCH_SECONDS = 2.0
WATCH_STEP_SECONDS = 0.4


# These show in the player itself. The queue is asked after them only when it can have changed.
SEEN_IN_THE_PLAYER = {"play", "pause", "play_pause", "volume_set", "seek", "shuffle_set", "repeat_set"}
LINE_STAYS = {"play", "pause", "play_pause", "volume_set", "seek"}
# After the usual looks, for a slow speaker. A look is one small request.
LAST_LOOKS = (1.4, 2.2)
VOLUME_STEP = 2
# When the list of liked songs is asked whether a like arrived. Spotify accepted it, and the list may be a little
# behind, so only the last "no" counts.
LIKE_CHECK_PAUSES = (2.0, 4.0, 9.0)
# After a playlist ended, Spotify goes on with similar songs and locks repeat. A start of the playlist unlocks it, but
# only when the speaker has taken the start.
REPEAT_AFTER_START_PAUSES = (0.4, 0.8, 1.5, 3.0)


def expected_playing_for_command(command_type: str, command: dict[str, Any] | None = None, *, currently_playing: bool | None = None) -> bool | None:
    if command_type in {"play", "next", "previous", "select_source", "play_library_item", "play_last"}:
        return True
    if command_type == "pause":
        return False
    if command_type == "play_pause":
        return not bool(currently_playing)
    if command_type == "transfer" and command is not None:
        play = command.get("play", True)
        return bool(play) if isinstance(play, bool) else True
    return None


def track_id_from_command_or_state(command: dict[str, Any], state: PlaybackSnapshot | None) -> str:
    episode = CommandRefused("An episode of a podcast cannot be in the liked songs.", NOT_ALLOWED)
    playing = {"id": state.item_id, "uri": state.item_uri} if state is not None else None
    track_id = command.get("track_id") or command.get("id")
    track_uri = command.get("track_uri") or command.get("uri")
    if is_episode({"uri": track_uri}):
        raise episode
    if isinstance(track_id, str) and track_id:
        near = [playing, state.next_track, state.previous_track, *state.upcoming] if state is not None else []
        if any(is_episode(track) and track["id"] == track_id for track in near):
            raise episode
        return track_id

    if isinstance(track_uri, str) and track_uri.startswith("spotify:track:"):
        parsed_track_id = track_uri.rsplit(":", 1)[-1]
        if parsed_track_id:
            return parsed_track_id

    if is_episode(playing):
        raise episode
    if state and state.item_id:
        return state.item_id
    if state and state.item_uri and state.item_uri.startswith("spotify:track:"):
        parsed_track_id = state.item_uri.rsplit(":", 1)[-1]
        if parsed_track_id:
            return parsed_track_id

    if state is not None and state.title:
        raise CommandRefused("Only a song of Spotify can be in the liked songs.", NOT_ALLOWED)
    raise ValueError("track save command requires track_id, track_uri, or current track state.")


async def handle_mqtt_request(command: dict[str, Any]) -> dict[str, Any]:
    request_type = command.get("type")
    request_id = command.get("request_id") if isinstance(command.get("request_id"), str) else None
    offset = int(command.get("offset") or 0)
    limit = int(command.get("limit") or 3)
    page = int(command.get("page") or 0)

    if request_type == "library_root":
        payload = await library_payloads.build_library_root_payload(runtime.spotify)
        await runtime.broker.publish_mqtt_retained("library/root", payload)
        return {"published_topic": runtime.broker.mqtt_topic("library/root"), "published_version": payload["version"]}

    if request_type == "library_page":
        kind = command.get("kind")
        if not isinstance(kind, str):
            raise ValueError("library_page requires string kind.")
        payload = await library_payloads.build_library_page_payload(
            runtime.spotify,
            request_id=request_id,
            page=page,
            kind=kind,
            offset=offset,
            limit=limit,
            parent_uri=command.get("parent_uri") if isinstance(command.get("parent_uri"), str) else None,
        )
        await runtime.broker.publish_mqtt_retained("library/page", payload)
        return {"published_topic": runtime.broker.mqtt_topic("library/page"), "published_version": payload["version"]}

    if request_type == "library_playlists":
        requested_limit = command.get("limit")
        window_limit = min(10, max(1, int(requested_limit))) if requested_limit is not None else None
        if offset == 0:
            library_payloads.read_playlists.window = window_limit
        payload = await library_payloads.build_full_playlists_payload(
            runtime.spotify, request_id=request_id, offset=offset, limit=window_limit
        )
        await runtime.broker.publish_mqtt_retained("library/playlists", payload)
        return {"published_topic": runtime.broker.mqtt_topic("library/playlists"), "published_version": payload["version"]}

    if request_type == "devices":
        payload = await device_targets.build_devices_payload(runtime.spotify, request_id=request_id, offset=offset, limit=limit, refresh=True)
        await runtime.broker.publish_mqtt_retained("devices", payload)
        await scene.publish_scene(runtime.broker.current_state)
        page_payload = await device_targets.build_devices_page_payload(runtime.spotify, request_id=request_id, page=3, offset=offset, limit=limit)
        await runtime.broker.publish_mqtt_retained("library/page", page_payload)
        return {"published_topic": runtime.broker.mqtt_topic("devices"), "published_version": payload["version"]}

    if request_type == "refresh":
        await knob_state.refresh_and_publish(runtime.spotify, force_publish=True, wait=True)
        await knob_state.publish_mqtt_status()
        return {"state_version": runtime.broker.version}

    if request_type == "clock":
        return clock_payload(runtime.settings.time_zone)

    raise ValueError(f"Unsupported MQTT request type: {request_type}")


def starts_on_other_device(command: dict[str, Any]) -> bool:
    return command.get("transfer") is True


async def start_source(
    client: SpotifyClient,
    command: dict[str, Any],
    body: dict[str, Any],
    *,
    command_type: str,
    before: PlaybackSnapshot | None = None,
) -> None:
    """Start a playlist, album or track, on another speaker when the command asks for it."""
    if not starts_on_other_device(command):
        await device_targets.send_to_player(
            client, command_type, command.get("device_id"), lambda device_id: client.play(body=body, device_id=device_id)
        )
        return

    device_id = device_targets.explicit_device_id(command.get("device_id"))
    if device_id is None:
        raise ValueError(f"{command_type} with transfer requires device_id.")
    readiness = await device_targets.target_device_readiness(client, TargetDevice(device_id=device_id), refresh=True)
    if not readiness.get("safe_for_live_control", False):
        raise DeviceNotSafeForControl(command_type, readiness.get("risks", []))

    play = StartAttempt(client, command, body, device_id, command_type=command_type, before=before)
    try:
        await play.directly()
    except httpx.HTTPStatusError as exc:
        if not blames_device(exc.response):
            raise
        with patience(None):  # Once the old music is paused, waiting is better than silence.
            await move_and_start(play, refusal=exc)
    # Later commands without a device, volume above all, have to reach the speaker that plays now.
    runtime.store.set_target_device(TargetDevice(device_id=device_id))


async def start_last(client: SpotifyClient, command: dict[str, Any]) -> dict[str, Any]:
    """Start the last playlist in its room, and return the command as one for that source and speaker.

    Spotify is asked first: other music must not be interrupted, and the session may still hold the place.
    """
    if device_targets.last_room() is None:
        await device_targets.current_devices(client, refresh=True)
    playlist, room = library_payloads.last_playlist(), device_targets.last_room()
    if playlist is None:
        raise CommandRefused("play_last: the last playlist is not in the library", FAILED)
    if room is None:
        raise DeviceNotSafeForControl("play_last", ["target_not_found"])
    uri, device_id = playlist["uri"], room["id"]
    if command.get("uri") not in (None, uri) or command.get("device_id") not in (None, device_id):
        raise CommandRefused("play_last: another playlist or room was the last one", FAILED)

    readable, state = await read_player(client)
    if not readable:
        raise CommandRefused("play_last: the player could not be read", SPOTIFY_BUSY)
    if state is not None and state.is_playing:
        raise CommandRefused("play_last: music already plays", NOT_ALLOWED)

    source = {"uri": uri, "device_id": device_id, "transfer": True}
    if state is not None and playing_playlist(state) == uri and state.item_uri:
        place = {"context_uri": uri, "offset": {"uri": state.item_uri}, "position_ms": state.progress_ms or 0}
        try:
            # On the same speaker an empty body goes on exactly there, with the queue.
            body = {} if state.device_id == device_id else place
            await start_source(client, source, body, command_type="play_last", before=state)
            return source
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500 or exc.response.status_code == 429 or blames_device(exc.response):
                raise
            # The song is no longer in the playlist, the session cannot go on, or somebody was faster.
            readable, state = await read_player(client)
            if not readable or (state is not None and state.is_playing):
                raise CommandRefused("play_last: music already plays", NOT_ALLOWED) from exc
    first = {"context_uri": uri, "offset": {"position": 0}, "position_ms": 0}
    await start_source(client, source, first, command_type="play_last", before=state)
    return source


async def read_player(client: SpotifyClient) -> tuple[bool, PlaybackSnapshot | None]:
    """Whether the player could be read, and its state. Any unusable answer counts as unreadable."""
    try:
        async with asyncio.timeout(READ_LIMIT_SECONDS):
            return True, await client.playback_state()
    except Exception:
        return False, None


class StartAttempt:
    """Starts one source on one speaker, and finds out whether that worked.

    A server error or a lost answer can hide a start that worked, so the player decides.
    A clear refusal is raised at once.
    """

    def __init__(
        self,
        client: SpotifyClient,
        command: dict[str, Any],
        body: dict[str, Any],
        device_id: str,
        *,
        command_type: str,
        before: PlaybackSnapshot | None,
    ) -> None:
        self.client = client
        self.device_id = device_id
        self.before = before
        self._command = command
        self._body = body
        self._command_type = command_type

    async def directly(self) -> None:
        """Nothing has been moved yet, so stop as soon as the situation is unclear."""
        for last_try in (False, True):
            error = await self._play()
            if error is None:
                return
            readable, state = await read_player(self.client)
            if not readable:
                raise StartOutcomeUnclear(f"the start failed and the player could not be read: {error}") from error
            if self.has_started(state):
                return
            if last_try:
                raise error

    async def after_move(self) -> None:
        """The old music is paused, so try harder and look longer before giving up."""
        error: httpx.HTTPError | None = None
        for _ in range(2):
            try:
                failure = await self._play()
            except httpx.HTTPStatusError:
                if error is None:
                    raise
                break  # Refused now, but the first try may still take effect.
            if failure is None:
                return
            error = failure
            _, state = await read_player(self.client)
            if self.has_started(state):
                return
        loop = asyncio.get_running_loop()
        until = loop.time() + WATCH_SECONDS
        while loop.time() < until:
            await asyncio.sleep(WATCH_STEP_SECONDS)
            _, state = await read_player(self.client)
            if self.has_started(state):
                return
        if error is not None:
            raise error

    async def _play(self) -> httpx.HTTPError | None:
        try:
            await self.client.play(body=self._body, device_id=self.device_id)
            return None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise
            error: httpx.HTTPError = exc
        except httpx.TransportError as exc:
            error = exc
        await asyncio.sleep(PLAY_ON_DEVICE_SETTLE_SECONDS)
        return error

    def has_started(self, state: PlaybackSnapshot | None) -> bool:
        started, _ = command_state_convergence(self._command_type, self._command, self.before, state, True)
        return started is True

    def is_loaded(self, state: PlaybackSnapshot | None) -> bool:
        """Whether the session holds the new source, on any speaker, playing or not."""
        if state is None:
            return False
        return self.has_started(state.model_copy(update={"is_playing": True, "device_id": self.device_id}))


async def move_and_start(play: StartAttempt, *, refusal: httpx.HTTPStatusError) -> None:
    """Wake a sleeping speaker by moving the session to it, then start the new source there.

    Spotify documents play=false as "keep the current playback state": it does not stop music. So
    other music is paused first, and never sounds on the new speaker. If the start then fails, the old
    music goes on where it was, because silence is not what anybody asked for.
    """
    client = play.client
    readable, state = await read_player(client)
    if not readable:
        raise refusal
    old = state if state is not None and state.is_playing and state.device_id != play.device_id else None
    if old is not None and not old.device_id:
        # Without an id the music could not be brought back, so leave everything as it is.
        raise refusal
    if state is not None:
        # Newer than what the command started with: the old music may have reached its next track.
        play.before = state

    limit = asyncio.get_running_loop().time() + MOVE_LIMIT_SECONDS
    moved = False
    try:
        async with asyncio.timeout_at(limit - BRING_BACK_SECONDS):
            if old is not None:
                await client.pause(old.device_id)
            moved = True
            await client.transfer_playback(play.device_id, False)
            await asyncio.sleep(PLAY_ON_DEVICE_SETTLE_SECONDS)
            await play.after_move()
    except Exception as exc:
        failure = TimeoutError("Spotify did not answer in time") if isinstance(exc, TimeoutError) else exc
        pause_refused = not moved and isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500
        if old is None or pause_refused:
            raise failure from None
        if await finish_or_bring_back(play, old, moved=moved, limit=limit, cause=failure):
            return
        raise failure from None
    finally:
        # Also after a failure, the knob soon shows what is really playing.
        background.poller.request_immediate_check()


async def finish_or_bring_back(
    play: StartAttempt,
    old: PlaybackSnapshot,
    *,
    moved: bool,
    limit: float,
    cause: Exception,
) -> bool:
    """After a failed start: return True when the new source is there after all, else resume the old."""
    client = play.client
    try:
        async with asyncio.timeout_at(limit):
            if not moved:
                try:
                    await twice(lambda: client.play(device_id=old.device_id))
                except httpx.HTTPStatusError as exc:
                    # Spotify refuses to resume music that plays: the pause never happened.
                    if exc.response.status_code != 403:
                        raise
                return False
            readable, state = await read_player(client)
            # With the same source before and after, the move back below is right in any case.
            if readable and play.is_loaded(state) and not play.is_loaded(old):
                # Moving the session back now would play the new source in the old room.
                if state.device_id != play.device_id:
                    await client.transfer_playback(play.device_id, True)
                elif not state.is_playing:
                    await client.play(device_id=play.device_id)
                return True
            if not readable:
                try:
                    await play_again(client, old)
                    return False
                except httpx.HTTPError as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                        raise
                    # The session most likely still holds the old music, so simply move it back.
            await twice(lambda: client.transfer_playback(old.device_id, True))
            return False
    except Exception:
        raise StartOutcomeUnclear(f"the start failed and the previous music stays paused: {cause}") from cause


async def twice(action: Callable[[], Awaitable[None]]) -> None:
    """Both ways back can be repeated safely, and a server error is no reason to leave silence."""
    try:
        await action()
        return
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code < 500:
            raise
    except httpx.TransportError:
        pass
    await asyncio.sleep(PLAY_ON_DEVICE_SETTLE_SECONDS)
    await action()


async def play_again(client: SpotifyClient, old: PlaybackSnapshot) -> None:
    """Name the old music, because nobody knows what the session holds by now."""
    context = old.raw.get("context") if isinstance(old.raw, dict) else None
    context_uri = context.get("uri") if isinstance(context, dict) else None
    position = {"position_ms": old.progress_ms or 0}
    if not old.item_uri:
        await client.transfer_playback(old.device_id, True)
        return
    if context_uri:
        try:
            await client.play(
                body={"context_uri": context_uri, "offset": {"uri": old.item_uri}, **position}, device_id=old.device_id
            )
            return
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500 or exc.response.status_code == 429:
                raise
            # Not every kind of source can be started at a given track.
    await client.play(body={"uris": [old.item_uri], **position}, device_id=old.device_id)


def playback_identity(state: PlaybackSnapshot | None) -> str | None:
    if state is None:
        return None
    return state.item_id or state.item_uri


def command_state_convergence(
    command_type: str,
    command: dict[str, Any],
    before: PlaybackSnapshot | None,
    after: PlaybackSnapshot | None,
    expected_playing: bool | None,
) -> tuple[bool | None, str]:
    if after is None:
        return False, "no_active_playback"

    if command_type in {"play", "pause", "play_pause"}:
        if expected_playing is None:
            return None, "playing_expectation_unavailable"
        return after.is_playing == expected_playing, "playing_state_matches" if after.is_playing == expected_playing else "playing_state_mismatch"

    if command_type in {"select_source", "play_library_item", "play_last"}:
        if starts_on_other_device(command):
            # The old speaker may still play the wanted source, so the device has to match as well.
            if after.device_id != command.get("device_id"):
                return False, "device_mismatch"
            if not after.is_playing:
                return False, "playback_not_started"
        expected_item = command.get("item_uri")
        if not isinstance(expected_item, str):
            offset = command.get("offset")
            expected_item = offset.get("uri") if isinstance(offset, dict) else None
        if isinstance(expected_item, str) and expected_item:
            return after.item_uri == expected_item, "item_matches" if after.item_uri == expected_item else "item_mismatch"
        expected_context = command.get("context_uri") or command.get("uri")
        raw_context = after.raw.get("context") if isinstance(after.raw, dict) else None
        observed_context = raw_context.get("uri") if isinstance(raw_context, dict) else None
        if isinstance(expected_context, str) and expected_context and observed_context:
            return observed_context == expected_context, "context_matches" if observed_context == expected_context else "context_mismatch"
        if not after.is_playing:
            return False, "playback_not_started"
        # Without a context, "playing" may still describe the track from before the command.
        before_id = playback_identity(before)
        if before is None or not before_id:
            return True, "playback_started"
        if playback_identity(after) != before_id:
            return True, "track_changed"
        if before.progress_ms is not None and after.progress_ms is not None and after.progress_ms + 1500 < before.progress_ms:
            return True, "track_restarted"
        return False, "context_unavailable"

    if command_type == "transfer":
        expected_device = command.get("device_id")
        device_matches = isinstance(expected_device, str) and after.device_id == expected_device
        playing_matches = expected_playing is None or after.is_playing == expected_playing
        confirmed = bool(device_matches and playing_matches)
        return confirmed, "device_and_playing_match" if confirmed else "transfer_state_mismatch"

    if command_type == "volume_set":
        expected_volume = command.get("volume_percent")
        if not isinstance(expected_volume, int) or after.device_volume_percent is None:
            return None, "volume_observation_unavailable"
        if after.device_volume_percent == expected_volume:
            return True, "volume_matches"
        # Some speakers have fewer steps, and name the one that they took.
        rounded = (
            abs(after.device_volume_percent - expected_volume) <= VOLUME_STEP
            and before is not None
            and before.device_id == after.device_id
            and before.device_volume_percent not in (None, after.device_volume_percent)
            and not runtime.broker.volume.is_old(after)
        )
        return rounded, "volume_matches" if rounded else "volume_mismatch"

    if command_type == "seek":
        expected_position = command.get("position_ms")
        if not isinstance(expected_position, int) or after.progress_ms is None:
            return None, "position_observation_unavailable"
        confirmed = abs(after.progress_ms - expected_position) <= 5000
        return confirmed, "position_matches" if confirmed else "position_mismatch"

    if command_type == "shuffle_set":
        expected_shuffle = command.get("enabled")
        if not isinstance(expected_shuffle, bool) or after.shuffle_state is None:
            return None, "shuffle_observation_unavailable"
        return after.shuffle_state == expected_shuffle, "shuffle_matches" if after.shuffle_state == expected_shuffle else "shuffle_mismatch"

    if command_type == "repeat_set":
        expected_repeat = command.get("mode")
        if not isinstance(expected_repeat, str) or after.repeat_state is None:
            return None, "repeat_observation_unavailable"
        return after.repeat_state == expected_repeat, "repeat_matches" if after.repeat_state == expected_repeat else "repeat_mismatch"

    if command_type in {"save_current_track", "unsave_current_track"}:
        if after.item_saved is None:
            return None, "saved_state_observation_unavailable"
        expected_saved = command_type == "save_current_track"
        return after.item_saved == expected_saved, "saved_state_matches" if after.item_saved == expected_saved else "saved_state_mismatch"

    return None, "no_specific_convergence_rule"


def what_changes(command_type: str, command: dict[str, Any], expected_playing: bool | None) -> dict[str, Any]:
    if command_type == "seek":
        return {"progress_ms": command["position_ms"]}
    values = {"volume_set": "volume_percent", "shuffle_set": "enabled", "repeat_set": "mode"}
    value = command[values[command_type]] if command_type in values else expected_playing
    return {FIELD_OF_COMMAND[command_type]: value}


async def look_until_changed(
    client: SpotifyClient,
    *,
    command_type: str,
    command: dict[str, Any],
    before: PlaybackSnapshot | None,
    expected_playing: bool | None,
    pauses: tuple[float, ...],
) -> dict[str, Any]:
    """One request per look, because the player alone decides. Only the last answer is published.

    `pauses` count from the first look. An answer without the change is an old one, not news for the knob.
    """
    broker, clock = runtime.broker, asyncio.get_running_loop().time
    started_at = clock()
    state: PlaybackSnapshot | None = None
    answered, confirmed, reason = False, False, "state_not_refreshed"
    for pause in (0.0, *pauses):
        if pause > clock() - started_at:
            await asyncio.sleep(pause - (clock() - started_at))
        if command_type == "volume_set" and broker.newer_volume_waits():
            return result_of_check(True, "superseded_by_newer_volume", False, clock() - started_at)
        if command_type in SWITCHES and broker.newer_switch_waits():
            return result_of_check(True, "superseded_by_newer_switch", False, clock() - started_at)
        try:
            state = await client.playback_state()
        except SpotifyPaused:
            if broker.current_state is None:
                break
            # Spotify took the command and may not be asked for a while. The next poll tells more.
            await broker.amend(what_changes(command_type, command, expected_playing), force=True)
            if command_type == "volume_set":
                hold_volume()
            return result_of_check(True, "accepted_by_spotify", True, clock() - started_at)
        except Exception as exc:
            broker.mark_spotify_error(exc)
            continue
        answered = True
        matches, reason = command_state_convergence(command_type, command, before, state, expected_playing)
        if matches is None:
            reason = f"{reason}:authoritative_refresh"
        confirmed = matches is not False
        if confirmed:
            break
    if command_type == "volume_set" and state is not None:
        if confirmed:
            broker.volume.was_seen(state)
        elif broker.volume.is_old(state):
            # Spotify took it and only shows it late. That is no failure, so the asked volume stays for a while.
            confirmed, reason = True, "accepted_not_seen_yet"
            hold_volume()
    if answered and state is not None:
        known = broker.with_known_line(state) if command_type in LINE_STAYS else None
        if known is None:
            try:
                state = await client.completed(state)
            except Exception as exc:
                broker.mark_spotify_error(exc)
                state.queue_known = False
        else:
            state = known
    published = answered and await broker.publish_if_changed(state, force=True)
    return result_of_check(confirmed and published, reason, published, clock() - started_at)


def hold_volume() -> None:
    """At the end of the hold one look decides, also when the regular ones are far apart by then."""
    volume = runtime.broker.volume
    volume.hold()
    held = volume.held

    async def look_again() -> None:
        await asyncio.sleep(HOLD_SECONDS)
        if volume.held is held:
            background.poller.request_immediate_check()

    if held is not None:
        runtime.broker.run_in_background(look_again())


async def refresh_until_command_converged(
    client: SpotifyClient,
    *,
    command_type: str,
    command: dict[str, Any],
    before: PlaybackSnapshot | None,
    expected_playing: bool | None,
    follow_up_delays: tuple[float, ...],
) -> dict[str, Any]:
    if command_type in SEEN_IN_THE_PLAYER and not (command_type == "play" and playback_body_from_mqtt(command)):
        return await look_until_changed(
            client, command_type=command_type, command=command, before=before, expected_playing=expected_playing,
            pauses=(*follow_up_delays, *LAST_LOOKS),
        )
    started_at = asyncio.get_running_loop().time()
    published_state = False
    confirmed: bool | None = None
    confirmation_reason = "state_not_refreshed"
    checkpoints = (0.0, *follow_up_delays)
    for checkpoint in checkpoints:
        elapsed = asyncio.get_running_loop().time() - started_at
        if checkpoint > elapsed:
            await asyncio.sleep(checkpoint - elapsed)
        published = await knob_state.refresh_after_successful_command(client)
        published_state = published_state or published
        confirmed, confirmation_reason = command_state_convergence(
            command_type,
            command,
            before,
            runtime.broker.current_state,
            expected_playing,
        )
        if confirmed is True:
            break
        if confirmed is None and published:
            confirmed = True
            confirmation_reason = f"{confirmation_reason}:authoritative_refresh"
            break

    return result_of_check(
        bool(confirmed and published_state),
        confirmation_reason,
        published_state,
        asyncio.get_running_loop().time() - started_at,
    )


def command_follow_up_delays(command_type: str, follow_up: bool, combined_start: bool) -> tuple[float, ...]:
    if combined_start:
        return runtime.settings.play_on_device_refresh_delays
    return runtime.settings.command_followup_refresh_delays_for(command_type) if follow_up else ()


async def handle_mqtt_command(command: dict[str, Any]) -> dict[str, Any]:
    with patience(runtime.COMMAND_PATIENCE_SECONDS):
        return await carry_out(command)


async def carry_out(command: dict[str, Any]) -> dict[str, Any]:
    command_type = command.get("type")
    if not isinstance(command_type, str):
        raise ValueError("MQTT command requires a string 'type'.")
    request_id = command.get("request_id")
    if not isinstance(request_id, str):
        request_id = None
    command_policy = mqtt_command_policy(command_type)
    runtime.broker.command_begins(command_type)
    if command_type in {"repeat_set", "select_source", "play_library_item", "play_last"}:
        RepeatWish.now = None
    if command_type in SKIP_COMMANDS:
        return await handle_skip(command_type, command, request_id)
    before_state = runtime.broker.current_state.model_copy(deep=True) if runtime.broker.current_state is not None else None
    currently_playing = before_state.is_playing if before_state is not None else None
    expected_playing = expected_playing_for_command(command_type, command, currently_playing=currently_playing)
    await knob_state.publish_mqtt_status(
        command_type=command_type,
        command_request_id=request_id,
        command_pending=True,
        command_metadata={"phase": "pending"},
    )

    async def send(to_device: Callable[[str | None], Awaitable[None]]) -> None:
        await device_targets.send_to_player(runtime.spotify, command_type, command.get("device_id"), to_device)

    try:
        if command_type == "play_pause":
            switch = runtime.spotify.pause if currently_playing else runtime.spotify.play
            await send(lambda device_id: switch(device_id=device_id))
        elif command_type == "play":
            body = playback_body_from_mqtt(command)
            await send(lambda device_id: runtime.spotify.play(body=body, device_id=device_id))
        elif command_type == "pause":
            await send(lambda device_id: runtime.spotify.pause(device_id=device_id))
        elif command_type == "volume_set":
            volume_percent = command.get("volume_percent")
            if not isinstance(volume_percent, int):
                raise ValueError("volume_set requires integer volume_percent.")
            if not 0 <= volume_percent <= 100:
                raise ValueError("volume_percent must be between 0 and 100.")
            if runtime.broker.current_state and not runtime.broker.current_state.volume_control_supported:
                result = {
                    "ok": False,
                    "phase": "failed",
                    "ignored": True,
                    "reason": "volume_control_unsupported",
                    "state_version": runtime.broker.version,
                    "published_state": False,
                    "state_refresh_ok": None,
                    "state_publish_forced": False,
                    "state_confirmed": False,
                    "confirmation_reason": "volume_control_unsupported",
                    "playback_affecting": command_policy.playback_affecting,
                    "error_envelope": error_envelope(
                        NOT_ALLOWED,
                        "volume control unsupported",
                        error_type="VolumeControlUnsupported",
                        source="mqtt_command",
                    ),
                }
                await knob_state.publish_mqtt_status(
                    command_type=command_type,
                    command_request_id=request_id,
                    command_pending=False,
                    command_ok=False,
                    command_error="volume control unsupported",
                    command_metadata=result,
                )
                return result
            if before_state is not None:
                before_state.device_volume_percent = runtime.broker.volume.real(before_state)

            async def set_volume(device_id: str | None) -> None:
                await runtime.spotify.set_volume(volume_percent, device_id)
                runtime.broker.volume.sent(volume_percent, device_id, before_state)

            if runtime.broker.volume_was_sent_ahead():
                runtime.broker.volume.sent(volume_percent, None, before_state)
            else:
                await send(set_volume)
        elif command_type == "seek":
            position_ms = command.get("position_ms")
            if not isinstance(position_ms, int) or position_ms < 0:
                raise ValueError("seek requires non-negative integer position_ms.")
            await send(lambda device_id: runtime.spotify.seek(position_ms, device_id))
        elif command_type == "select_source":
            context_uri = command.get("uri") or command.get("context_uri")
            if not isinstance(context_uri, str) or not context_uri:
                raise ValueError("select_source requires uri or context_uri.")
            wish = repeat_wish(command)
            await start_source(runtime.spotify, command, {"context_uri": context_uri}, command_type=command_type, before=before_state)
            if wish is not None:
                runtime.broker.run_in_background(RepeatWish(wish).fulfil(runtime.spotify, command.get("device_id")))
        elif command_type == "transfer":
            device_id = command.get("device_id")
            if not isinstance(device_id, str) or not device_id:
                raise ValueError("transfer requires device_id.")
            await device_targets.move_to_device(runtime.spotify, device_id, play=bool(command.get("play", True)))
            if command.get("set_target"):
                runtime.store.set_target_device(TargetDevice(device_id=device_id))
        elif command_type == "shuffle_set":
            enabled = command.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("shuffle_set requires boolean enabled.")
            await send(lambda device_id: runtime.spotify.set_shuffle(enabled, device_id))
        elif command_type == "repeat_set":
            mode = command.get("mode")
            if not isinstance(mode, str):
                raise ValueError("repeat_set requires string mode.")
            await send(lambda device_id: runtime.spotify.set_repeat(mode, device_id))
        elif command_type in ("save_current_track", "unsave_current_track"):
            result = await set_like(track_id_from_command_or_state(command, before_state), command_type == "save_current_track")
            return await finish_checked_command(command_type, request_id, result, expected_playing)
        elif command_type == "play_library_item":
            await start_source(runtime.spotify, command, play_library_item_body(command), command_type=command_type, before=before_state)
        elif command_type == "play_last":
            # From here on it is the start of a named playlist in a named room.
            command = await start_last(runtime.spotify, command)
        else:
            raise ValueError(f"Unsupported MQTT command type: {command_type}")

        runtime.broker.mark_mqtt_command_accepted()
        command_metadata: dict[str, Any] = {
            "phase": "accepted",
            "playback_affecting": command_policy.playback_affecting,
        }
        if expected_playing is not None:
            command_metadata["expected_playing"] = expected_playing
        await knob_state.publish_mqtt_status(
            command_type=command_type,
            command_request_id=request_id,
            command_pending=True,
            command_metadata=command_metadata,
        )
        device_refresh_ok: bool | None = None
        combined_start = command_type in {"select_source", "play_library_item", "play_last"} and starts_on_other_device(command)
        if command_policy.refresh_devices or combined_start:
            device_refresh_ok = await knob_state.refresh_devices_after_successful_command(runtime.spotify)
        result = await refresh_until_command_converged(
            runtime.spotify,
            command_type=command_type,
            command=command,
            before=before_state,
            expected_playing=expected_playing,
            follow_up_delays=command_follow_up_delays(command_type, command_policy.follow_up_refresh, combined_start),
        )
        if result["state_confirmed"]:
            runtime.broker.command_settled(command_type, before_state, runtime.broker.current_state)
        if result["state_confirmed"] and command_type == "select_source":
            note_first_song(command, before_state)
        if device_refresh_ok is not None:
            result["device_refresh_ok"] = device_refresh_ok
            result["published_devices"] = device_refresh_ok
        return await finish_checked_command(command_type, request_id, result, expected_playing)
    except Exception as exc:
        await knob_state.publish_mqtt_status(
            command_type=command_type,
            command_request_id=request_id,
            command_pending=False,
            command_ok=False,
            command_error=str(exc),
            command_metadata={"phase": "failed", "state_confirmed": False},
        )
        raise


class RepeatWish:
    """Repeat for a playlist that was just started. Only the last wish counts."""

    now: "RepeatWish | None" = None

    def __init__(self, mode: str) -> None:
        self.mode = mode
        RepeatWish.now = self

    async def fulfil(self, client: SpotifyClient, device_id: Any) -> None:
        try:
            for pause in REPEAT_AFTER_START_PAUSES:
                await asyncio.sleep(pause)
                if RepeatWish.now is not self:
                    return
                try:
                    await device_targets.send_to_player(client, "repeat_set", device_id, lambda target: client.set_repeat(self.mode, target))
                except Exception as exc:
                    runtime.broker.mark_spotify_error(exc)
                    if isinstance(exc, SpotifyPaused):
                        return
                    continue
                await knob_state.refresh_after_successful_command(client)
                return
        finally:
            if RepeatWish.now is self:
                RepeatWish.now = None


def repeat_wish(command: dict[str, Any]) -> str | None:
    mode = command.get("repeat")
    if mode is not None and mode not in {"off", "context", "track"}:
        raise ValueError("repeat must be off, context, or track.")
    return mode


async def set_like(track_id: str, saved: bool) -> dict[str, Any]:
    """Done when Spotify took it: it writes the list itself, and no speaker is involved. The check comes later."""
    started_at = asyncio.get_running_loop().time()
    if saved:
        await runtime.spotify.save_track(track_id)
    else:
        # The song can be in the list under another id of the same recording.
        await runtime.spotify.remove_saved_track(",".join(runtime.broker.hearts.ids(track_id)[:MOST_IDS]))
    runtime.broker.mark_mqtt_command_accepted()
    await runtime.broker.set_heart(track_id, saved)
    runtime.broker.run_in_background(check_like(runtime.spotify, track_id, saved))
    seconds = asyncio.get_running_loop().time() - started_at
    return result_of_check(True, "accepted_by_spotify", True, seconds) | {"track_saved": saved}


async def check_like(client: SpotifyClient, track_id: str, saved: bool) -> None:
    """If the list of liked songs keeps saying the opposite, the knob gets the truth."""
    answer: bool | None = None
    for pause in LIKE_CHECK_PAUSES:
        await asyncio.sleep(pause)
        if not runtime.broker.hearts.is_held(track_id, saved):
            return  # Another like came after this one.
        try:
            answers = await client.tracks_are_saved(runtime.broker.hearts.ids(track_id)[:MOST_IDS])
            answer = any(answers.values()) if answers else None
        except Exception as exc:
            runtime.broker.mark_spotify_error(exc)
            answer = None
        if answer is saved:
            return
    if answer is not None and runtime.broker.hearts.is_held(track_id, saved):
        await runtime.broker.set_heart(track_id, answer, hold=False)


def note_first_song(command: dict[str, Any], before: PlaybackSnapshot | None) -> None:
    """A playlist that was started without a song, not shuffled, plays its first one."""
    state = runtime.broker.current_state
    if state is None or state.shuffle_state is not False or command.get("offset") is not None:
        return
    uri = command.get("context_uri") or command.get("uri")
    context = playback_context(state)["uri"]
    # In the same list the old song can still be there, although the start is confirmed.
    if uri and uri == context and (before is None or playback_context(before)["uri"] != context):
        runtime.broker.context_starts.played(state)


async def finish_checked_command(
    command_type: str, request_id: str | None, result: dict[str, Any], expected_playing: bool | None
) -> dict[str, Any]:
    """Complete the result of a command after its check, and publish the status that belongs to it."""
    command_policy = mqtt_command_policy(command_type)
    result["phase"] = "confirmed" if result["state_confirmed"] else "failed"
    result["ok"] = result["state_confirmed"]
    result["playback_affecting"] = command_policy.playback_affecting
    if expected_playing is not None:
        result["expected_playing"] = expected_playing
    if command_policy.playback_affecting:
        result["queue_status_published"] = result["published_state"]
        result["queue_status_source"] = "retained_state_adjacent_tracks"
    command_error = None
    if not result["state_confirmed"]:
        command_error = f"command state did not converge: {result['confirmation_reason']}"
        result["error"] = command_error
        result["error_envelope"] = error_envelope(
            FAILED, command_error, error_type="CommandNotConfirmed", source="mqtt_command"
        )
    await knob_state.publish_mqtt_status(
        command_type=command_type,
        command_request_id=request_id,
        command_pending=False,
        command_ok=result["state_confirmed"],
        command_error=command_error,
        command_metadata=result,
    )
    return result


async def handle_skip(command_type: str, command: dict[str, Any], request_id: str | None) -> dict[str, Any]:
    """One "next" or "previous". Several in line are sent one after the other and checked once; see app/skips.py."""
    metadata = {
        "phase": "accepted",
        "playback_affecting": mqtt_command_policy(command_type).playback_affecting,
        "expected_playing": True,
    }
    burst = skips.take_burst()
    handed_over = False
    try:
        await knob_state.publish_mqtt_status(
            command_type=command_type,
            command_request_id=request_id,
            command_pending=True,
            command_metadata={"phase": "pending"},
        )
        await skips.send(runtime.spotify, burst, command_type, command)
        runtime.broker.mark_mqtt_command_accepted()
        await runtime.broker.tell_command_accepted()
        await knob_state.publish_mqtt_status(
            command_type=command_type,
            command_request_id=request_id,
            command_pending=True,
            command_metadata=metadata,
        )
        try:
            checked = await skips.check(runtime.spotify, burst)
        except skips.AnotherSkipWaits:
            handed_over = True
            # No word about a confirmation: this one gets none of its own.
            return metadata | {"confirmation_reason": "another_skip_follows"}
        except SpotifyPaused:
            # Spotify took it and may not be asked for a while. The next poll shows the song.
            return metadata | {"confirmation_reason": "accepted_by_spotify"}
        result = result_of_check(checked.confirmed, checked.reason, checked.published, checked.seconds)
        return await finish_checked_command(command_type, request_id, result, True)
    except Exception as exc:
        handed_over = runtime.broker.skip_waits()
        await knob_state.publish_mqtt_status(
            command_type=command_type,
            command_request_id=request_id,
            command_pending=False,
            command_ok=False,
            command_error=str(exc),
            command_metadata={"phase": "failed", "state_confirmed": False},
        )
        if not handed_over and (burst.steps or not burst.exact):
            # Those before it count on this check, or nobody knows whether this one happened.
            skips.tell_steps(burst)
            await knob_state.refresh_after_successful_command(runtime.spotify)
        raise
    finally:
        if handed_over:
            skips.leave_burst(burst)
        else:
            skips.end_burst()


def result_of_check(confirmed: bool, reason: str, published: bool, seconds: float) -> dict[str, Any]:
    after = runtime.broker.current_state
    return {
        "state_version": runtime.broker.version,
        "published_state": published,
        "state_refresh_ok": published,
        "state_publish_forced": True,
        "state_confirmed": confirmed,
        "confirmation_reason": reason,
        "convergence_ms": round(seconds * 1000, 3),
        "observed_playing": after.is_playing if after is not None else None,
        "observed_track_id": after.item_id if after is not None else None,
        "observed_track_uri": after.item_uri if after is not None else None,
        "observed_device_id": after.device_id if after is not None else None,
    }
