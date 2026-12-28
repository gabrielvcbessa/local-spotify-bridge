"""A limit for the endpoints that anybody on the network can read and that make the bridge ask Spotify.

They stay open, because the knob reads without a key. But whoever calls them in a loop must not use up what
Spotify allows, since the knob would then wait as well. The knob itself is far below the limit.
"""

import math
import time
from collections.abc import Callable

from fastapi import HTTPException, Request

from .security import configured_api_key, is_authorized


# Somebody who opens a few pages at once gets them all. After that one look every two seconds.
AT_ONCE = 20
SECONDS_PER_LOOK = 2.0


class OpenReads:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._left = float(AT_ONCE)
        self._counted_at = clock()

    def take(self) -> float:
        """0 when Spotify may be asked, otherwise the seconds until the next chance."""
        now = self._clock()
        self._left = min(float(AT_ONCE), self._left + (now - self._counted_at) / SECONDS_PER_LOOK)
        self._counted_at = now
        if self._left < 1:
            return (1 - self._left) * SECONDS_PER_LOOK
        self._left -= 1
        return 0.0


open_reads = OpenReads()


def wait_for(request: Request) -> float:
    if configured_api_key() and is_authorized(request):
        return 0.0
    return open_reads.take()


async def may_ask_spotify(request: Request) -> bool:
    """For answers that can also come from memory."""
    return wait_for(request) == 0


async def limited(request: Request) -> None:
    """For answers that only Spotify has."""
    seconds = wait_for(request)
    if seconds:
        raise HTTPException(
            status_code=429,
            detail="Too many requests that need Spotify. Send the access key, or wait.",
            headers={"Retry-After": str(math.ceil(seconds))},
        )
