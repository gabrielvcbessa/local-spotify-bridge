"""A volume that Spotify accepted and does not show yet.

Seen with the speaker of a computer: the player named the old volume for more than four seconds after the change
had been accepted, and the change had taken effect. The asked volume is then shown for a limited time instead of
the old one. Any other answer of Spotify counts at once.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

from .models import PlaybackSnapshot


HOLD_SECONDS = 30.0
# Once the new volume was seen, an old answer can still follow for a moment.
SEEN_SECONDS = 3.0


@dataclass
class _Sent:
    asked: int
    # The last volume that Spotify itself named before the command.
    real: int
    # Volumes of commands before this one, which can still show on the way.
    passed: frozenset[int]
    device_id: str | None
    # Shown instead of an old one until then. None while the command still looks.
    until: float | None = None
    seen: bool = False

    @property
    def old(self) -> frozenset[int]:
        return (self.passed | {self.real}) - {self.asked}


class LateVolume:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._sent: _Sent | None = None

    def real(self, state: PlaybackSnapshot | None) -> int | None:
        """What Spotify last named for this speaker, also when another volume is shown."""
        if state is None:
            return None
        sent = self._sent
        return sent.real if sent is not None and sent.device_id == state.device_id else state.device_volume_percent

    def sent(self, asked: int, device_id: str | None, state: PlaybackSnapshot | None) -> None:
        """Spotify accepted this volume for this speaker. It replaces the command before."""
        real, last = self.real(state), self._sent
        if state is None or real is None or device_id not in (None, state.device_id):
            self._sent = None
            return
        passed: frozenset[int] = frozenset()
        if last is not None and last.device_id == state.device_id and not (last.seen and self._is_over(last)):
            passed = last.passed | {last.asked}
        self._sent = _Sent(asked, real, passed, state.device_id)

    def is_old(self, state: PlaybackSnapshot | None) -> bool:
        """Whether this look says only what was known before the command."""
        sent = self._sent
        return (
            sent is not None
            and state is not None
            and state.device_id == sent.device_id
            and state.device_volume_percent in sent.old
        )

    def was_seen(self, state: PlaybackSnapshot) -> None:
        """The player names the asked volume, or the one that its speaker made of it."""
        sent, volume = self._sent, state.device_volume_percent
        if sent is None or volume is None or state.device_id != sent.device_id:
            return
        # Back to the volume from before: then the look proves nothing, and the one between can still show.
        proven = volume != sent.real or not sent.passed
        sent.passed |= {sent.real}
        sent.asked = sent.real = volume
        sent.until, sent.seen = self._clock() + (SEEN_SECONDS if proven else HOLD_SECONDS), True

    def hold(self) -> None:
        if self._sent is not None:
            self._sent.until = self._clock() + HOLD_SECONDS

    @property
    def held(self) -> object | None:
        """Tells one hold from another. None when nothing is shown that Spotify has not named."""
        sent = self._sent
        return sent if sent is not None and sent.until is not None and not sent.seen else None

    def end(self) -> None:
        """Something else may have changed the volume. The next look counts, whatever it says."""
        if self._sent is not None:
            self._sent.until = float("-inf")

    def shown(self, state: PlaybackSnapshot) -> int | None:
        """The volume to show for this look."""
        sent, volume = self._sent, state.device_volume_percent
        if sent is None or (volume is None and state.device_id == sent.device_id):
            return volume
        if sent.until is None or self._is_over(sent) or state.device_id != sent.device_id:
            self._sent = None
            return volume
        if volume == sent.asked:
            if not sent.seen:
                self.was_seen(state)
            return volume
        if volume in sent.old:
            return sent.asked
        self._sent = None  # Somebody else changed it.
        return volume

    def _is_over(self, sent: _Sent) -> bool:
        return sent.until is not None and self._clock() >= sent.until
