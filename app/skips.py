"""Next and previous: quick presses reach Spotify one right after the other, and one check follows the last.

A command holds the command lock until its check has ended. When another skip is the next in line, the running
one stops checking and leaves its burst here; that one goes on with it. So nothing is sent twice or in another
order, and only the last song is looked for.

After the last skip only the player is asked, until it names the right song. What comes next and whether the song
is saved is asked once, for that song. Nothing is published before.
"""

import asyncio
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import httpx

from . import device_targets, runtime
from .models import PlaybackSnapshot
from .play_history import is_track
from .spotify import SpotifyClient


# Spotify often names the old song for a second. These are the pauses before each question.
CHECK_PAUSES = (0.0, 0.3, 0.3, 0.3, 0.5, 0.5, 0.8, 0.8, 1.0)
CHECK_LIMIT_SECONDS = 10.0
# Another command, such as the volume, does not wait longer than this for a song that does not come.
OTHERS_WAIT_SECONDS = 2.5
# The regular poll looks every five seconds while music plays and the display is on.
STATE_IS_FRESH_SECONDS = 10.0
RESTARTED_MS = 1500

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


def plays_on_target() -> bool:
    """The last look at the player is new, and shows music on the stored speaker, in a state that takes commands."""
    target = runtime.store.get_target_device()
    state, seen_at = runtime.broker.current_state, runtime.broker.last_playback_check_monotonic
    return bool(
        target is not None
        and target.device_id
        and state is not None
        and seen_at is not None
        and time.monotonic() - seen_at <= STATE_IS_FRESH_SECONDS
        and state.is_playing
        and state.device_is_active
        and state.device_id == target.device_id
        and state.volume_control_supported
        and state.device_volume_percent
        and not (state.raw.get("device") or {}).get("is_restricted")
    )


async def send(client: SpotifyClient, burst: Burst, command_type: str, command: dict[str, Any]) -> None:
    """One request to Spotify. It is repeated only after the answer that there is no such player."""

    async def skip(device_id: str | None) -> None:
        call = client.next_track if command_type == "next" else client.previous_track
        try:
            await call(device_id=device_id)
        except Exception as exc:
            if may_have_happened(exc):
                burst.exact = False
            raise

    async def checked_device() -> str | None:
        return await device_targets.verified_live_control_device_id(client, None, command_type=command_type)

    explicit = device_targets.explicit_device_id(command.get("device_id"))
    if explicit:
        await skip(explicit)
    elif burst.device_checked:
        await skip(burst.device_id)
    elif plays_on_target():
        try:
            await skip(None)  # Where the music plays, also when it has just moved.
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            # Nothing plays any more, so nothing was skipped. The long way finds the speaker, or says why not.
            burst.device_id = await checked_device()
            await skip(burst.device_id)
        burst.device_checked = True
    else:
        burst.device_id = await checked_device()
        burst.device_checked = True
        await skip(burst.device_id)
    burst.steps.append(command_type)
    if command_type == "next":
        runtime.broker.mark_forward_transition_expected()
    else:
        runtime.broker.mark_back_transition_expected()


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


async def check(client: SpotifyClient, burst: Burst) -> Check:
    """Look until the player is where the skips lead, then publish it. Raises AnotherSkipWaits."""
    broker = runtime.broker
    started_at = time.monotonic()

    def left() -> float:
        return max(0.0, started_at + CHECK_LIMIT_SECONDS - time.monotonic())

    state: PlaybackSnapshot | None = None
    answered, confirmed, reason, last_seen = False, False, "state_not_refreshed", None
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
            broker.mark_spotify_error(exc)
            continue
        answered = True
        broker.mark_playback_check_succeeded()
        confirmed, reason = burst.judge(state, last_seen, asked_at)
        if confirmed:
            break
        last_seen = identity(state)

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
