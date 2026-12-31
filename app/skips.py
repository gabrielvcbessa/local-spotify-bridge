"""Next and previous: quick presses reach Spotify one right after the other, and one check follows the last.

A command holds the command lock until its check has ended. When another skip is the next in line, the running
one stops checking and leaves its burst here; that one goes on with it. So nothing is sent twice or in another
order, and only the last song is looked for.

A volume does not depend on the song. It is sent to Spotify while the check still runs, and confirmed in its turn.

After the last skip only the player is asked, until it names the right song. What comes next and whether the song
is saved is asked once, for that song. Nothing is published before.
"""

import asyncio
import contextlib
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import httpx

from . import device_targets, runtime
from .journal import about, journal
from .models import PlaybackSnapshot
from .play_history import is_track
from .spotify import SpotifyClient, SpotifyPaused


# Spotify often names the old song for a second. These are the pauses before each question.
CHECK_PAUSES = (0.0, 0.3, 0.3, 0.3, 0.5, 0.5, 0.8, 0.8, 1.0)
CHECK_LIMIT_SECONDS = 10.0
# Another command, such as the volume, does not wait longer than this for a song that does not come.
OTHERS_WAIT_SECONDS = 2.5
RESTARTED_MS = 1500
# "previous" with no known song before it, pressed in the first seconds: after this long it has started again.
NOTHING_BEFORE_SECONDS = 1.0
# Between two songs Spotify can say for a moment that something plays, but not what.
NAMELESS_LOOKS = 3

T = TypeVar("T")


class AnotherSkipWaits(Exception):
    """The command after this one is a skip too, and makes the check for both."""


@dataclass
class Burst:
    before: PlaybackSnapshot | None
    before_at: float | None
    steps: list[str] = field(default_factory=list)
    # False when nobody knows whether one of them happened.
    exact: bool = True
    # The answer of the device check, for all of them.
    device_id: str | None = None
    device_checked: bool = False
    sent_at: float | None = None
    # Spotify refused "previous" because no song comes before this one, so it was started again.
    started_again: bool = False

    @property
    def _line(self) -> list[dict[str, Any]] | None:
        """The songs that the known list names, when the steps can be counted on it."""
        if self.before is None or not self.before.next_track or not self.exact or set(self.steps) != {"next"}:
            return None
        return [self.before.next_track, *self.before.upcoming]

    def is_target(self, state: PlaybackSnapshot) -> bool:
        line = self._line or []
        return len(line) >= len(self.steps) and is_track(line[len(self.steps) - 1], state)

    def is_on_the_way(self, state: PlaybackSnapshot) -> bool:
        return any(is_track(track, state) for track in (self._line or [])[: len(self.steps) - 1])

    def songs_before(self) -> set[str]:
        """What a late answer can still name."""
        line = [self.before.item_id, *(track["id"] for track in (self._line or [])[: len(self.steps) - 1])] if self.before else []
        return {song for song in line if song}

    def _went_wrong_way(self, state: PlaybackSnapshot) -> bool:
        """The song before, after a "next" whose song nobody knew: rather an old answer than the end of the way."""
        previous = self.before.previous_track if self.before is not None and self._line is None else None
        return self.steps == ["next"] and previous is not None and is_track(previous, state)

    def restarted(self, state: PlaybackSnapshot, asked_at: float) -> bool:
        """"previous" can also start the same song again. A slow answer must not make a song look late."""
        before = self.before
        if "previous" not in self.steps or before is None or before.progress_ms is None or state.progress_ms is None:
            return False
        progress = before.progress_ms
        if before.is_playing and self.before_at is not None:
            # Where the song would be by then. The last look may be older than the seconds that decide here.
            progress += max(0, int((asked_at - self.before_at) * 1000))
            progress = min(progress, before.duration_ms or progress)
        return state.progress_ms + RESTARTED_MS < progress

    def may_have_started_again(self, state: PlaybackSnapshot, asked_at: float) -> bool:
        """The same song, no further than one that began with the skip.

        In its first seconds a song that has started again looks like one that has just gone on. Nobody hears the
        difference, so when no other song came, that is not a failure.
        """
        if not self.exact or self.sent_at is None or state.progress_ms is None or identity(state) != identity(self.before):
            return False
        return state.progress_ms <= (asked_at - self.sent_at) * 1000 + RESTARTED_MS

    @property
    def nothing_before(self) -> bool:
        return self.steps == ["previous"] and self.before is not None and self.before.previous_track is None

    def judge(self, state: PlaybackSnapshot | None, last_seen: str | None, asked_at: float) -> tuple[bool, str]:
        """Whether this is where the skips lead. `last_seen` is the song of the answer before."""
        if state is None:
            return False, "no_active_playback"
        old, new = identity(self.before), identity(state)
        if not old or not new:
            return True, "track_identity_unavailable:authoritative_refresh"
        if new == old:
            reached, reason = self.restarted(state, asked_at), "track_restarted"
        else:
            reached, reason = True, "track_changed"
        if not reached:
            return False, "track_unchanged"
        if self.is_on_the_way(state):
            return False, "track_on_the_way"
        # Without a list to count on, a song between is only recognized because the next answer names another.
        single = len(self.steps) == 1 and self.exact and not self._went_wrong_way(state)
        if single or self.is_target(state) or new == last_seen:
            return True, reason
        return False, "track_not_settled"


@dataclass
class Check:
    confirmed: bool
    reason: str
    published: bool
    seconds: float


# The burst that the next command in line takes over. Only read and written while the command lock is held.
_left: Burst | None = None


def identity(state: PlaybackSnapshot | None) -> str | None:
    return None if state is None else state.item_id or state.item_uri


def is_advertisement(state: PlaybackSnapshot) -> bool:
    return state.raw.get("currently_playing_type") == "ad"


def take_burst() -> Burst:
    global _left
    burst, _left = _left if runtime.broker.state_held else None, None
    if burst is None:
        before = runtime.broker.current_state
        burst = Burst(before.model_copy(deep=True) if before is not None else None, runtime.broker.current_state_at_monotonic)
        # The song of an earlier skip never came. Whether it still does, nobody knows.
        burst.exact = not runtime.broker.expected_steps
        runtime.broker.expect_steps(())
    runtime.broker.hold_state()
    return burst


def leave_burst(burst: Burst) -> None:
    """For the next command. The regular polls keep waiting."""
    global _left
    _left = burst


def tell_steps(burst: Burst) -> None:
    """For the way back: the songs between never show, only the skips tell that they were passed."""
    if burst.exact:
        runtime.broker.expect_steps(burst.steps)


def end_burst() -> None:
    runtime.broker.release_state()


async def send(client: SpotifyClient, burst: Burst, command_type: str, command: dict[str, Any]) -> None:
    """One request to Spotify. It is repeated only after the answer that there is no such player."""

    refused = False

    async def skip(device_id: str | None) -> None:
        nonlocal refused
        call = client.next_track if command_type == "next" else client.previous_track
        burst.sent_at = time.monotonic()
        try:
            await call(device_id=device_id)
        except Exception as exc:
            if may_have_happened(exc):
                burst.exact = False
            if command_type == "next" or not is_refusal(exc) or not await start_again(client, burst, device_id):
                raise
            refused = True

    explicit = device_targets.explicit_device_id(command.get("device_id"))
    if burst.device_checked and not explicit:
        await skip(burst.device_id)
    else:
        named = await device_targets.send_to_player(client, command_type, explicit, skip)
        if not explicit:
            burst.device_id, burst.device_checked = named, True
    burst.started_again = refused
    if refused:
        return  # No step: it is still the same song.
    burst.steps.append(command_type)
    if command_type == "next":
        runtime.broker.mark_forward_transition_expected()
    else:
        runtime.broker.mark_back_transition_expected()


def is_refusal(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403


async def start_again(client: SpotifyClient, burst: Burst, device_id: str | None) -> bool:
    """What a player does on "previous" when no song comes before. False when Spotify refuses this too."""
    burst.sent_at = time.monotonic()
    try:
        await client.seek(0, device_id=device_id)
        if not burst.steps and burst.before is not None and not burst.before.is_playing:
            await client.play()  # A skip starts the music as well.
    except Exception as exc:
        if isinstance(exc, SpotifyPaused):
            raise
        journal.record("start_again", problem=True, error=str(exc))
        return False
    return True


def may_have_happened(exc: Exception) -> bool:
    """A lost answer or a server error does not tell. A refusal does."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError) and not isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)


async def unless_a_skip_waits(work: Awaitable[T], limit: float) -> T:
    """Raises AnotherSkipWaits as soon as one comes, and TimeoutError after `limit` seconds."""
    asked = asyncio.ensure_future(work)
    skip = asyncio.ensure_future(runtime.broker.wait_for_skip())
    try:
        await asyncio.wait({asked, skip}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        if asked.done():
            return asked.result()
        if skip.done():
            raise AnotherSkipWaits
        raise TimeoutError
    finally:
        asked.cancel()
        skip.cancel()


async def send_volumes(client: SpotifyClient, burst: Burst, ended: asyncio.Event, sending: asyncio.Event) -> None:
    """Runs beside the check. A volume that Spotify does not take here is sent again in its turn."""
    broker = runtime.broker
    while not ended.is_set():
        command = broker.volume_in_line()
        if command is None:
            await broker.wait_for_command()
            continue
        state = broker.current_state
        if state is None or not state.volume_control_supported:
            return
        about.set(command.request_id)
        sending.set()
        try:
            await client.set_volume(command.volume, burst.device_id)
        except Exception as exc:
            journal.record("volume_ahead", problem=True, error=str(exc))
            return
        finally:
            sending.clear()
        command.sent_ahead = True


async def check(client: SpotifyClient, burst: Burst) -> Check:
    """See `look`. Meanwhile the volume goes on."""
    ended, sending = asyncio.Event(), asyncio.Event()
    volumes = asyncio.ensure_future(send_volumes(client, burst, ended, sending))
    try:
        return await look(client, burst)
    finally:
        # One that is on its way is waited for. Sent a second time, it could arrive after a newer one.
        ended.set()
        if not sending.is_set():
            volumes.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await volumes


async def look(client: SpotifyClient, burst: Burst) -> Check:
    """Look until the player is where the skips lead, then publish it. Raises AnotherSkipWaits."""
    broker = runtime.broker
    started_at = time.monotonic()

    def left() -> float:
        return max(0.0, started_at + CHECK_LIMIT_SECONDS - time.monotonic())

    state: PlaybackSnapshot | None = None
    answered, confirmed, reason, last_seen, nameless = False, False, "state_not_refreshed", None, 0
    again = False
    for pause in CHECK_PAUSES:
        if broker.skip_waits():
            raise AnotherSkipWaits
        if broker.command_waits and time.monotonic() - started_at > OTHERS_WAIT_SECONDS:
            break
        try:
            if pause:
                await unless_a_skip_waits(asyncio.sleep(pause), left())
            asked_at = time.monotonic()
            state = await unless_a_skip_waits(client.playback_state(), left())
        except TimeoutError:
            break
        except Exception as exc:
            if isinstance(exc, AnotherSkipWaits):
                raise
            if isinstance(exc, SpotifyPaused):
                tell_steps(burst)
                raise
            broker.mark_spotify_error(exc)
            continue
        answered = True
        broker.mark_playback_check_succeeded()
        confirmed, reason = burst.judge(state, last_seen, asked_at)
        again = state is not None and reason == "track_unchanged" and burst.may_have_started_again(state, asked_at)
        # In the first moment Spotify can still say that it is paused.
        if again and ((burst.started_again and state.is_playing) or (burst.nothing_before and asked_at - started_at >= NOTHING_BEFORE_SECONDS)):
            confirmed, reason = True, "track_restarted"
        if state is not None and state.is_playing and not identity(state) and not is_advertisement(state):
            nameless += 1
            confirmed = confirmed and nameless >= NAMELESS_LOOKS
        if confirmed:
            break
        last_seen = identity(state)

    if again and not confirmed:
        confirmed, reason = True, "track_restarted"
    published = False
    if answered:
        if state is not None:
            try:
                state = await unless_a_skip_waits(client.completed(state), max(1.0, left()))
            except AnotherSkipWaits:
                raise
            except Exception as exc:
                if not isinstance(exc, TimeoutError):
                    broker.mark_spotify_error(exc)
                state.queue_known = False  # The song is worth more than what comes after it.
        tell_steps(burst)
        if confirmed and identity(state) != identity(burst.before):
            broker.songs_left_behind(burst.songs_before() - {identity(state)})
        published = await broker.publish_if_changed(state, force=True)
        if reason == "track_restarted" or (confirmed and identity(state) == identity(burst.before)):
            broker.clear_back_transition_expected()
            broker.expect_steps(())
    return Check(confirmed and published, reason, published, time.monotonic() - started_at)
