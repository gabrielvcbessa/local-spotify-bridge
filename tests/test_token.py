"""An access token that Spotify takes back early."""

import asyncio

import httpx
import pytest

from app import spotify as spotify_module
from slow_spotify import Bridge, SlowSpotify


class Accounts:
    """Spotify with its login server. Only the tokens in `valid` are accepted."""

    def __init__(self, bridge):
        self.valid, self.handed_out, self.refused = {"new-1"}, 0, 0
        self.real = bridge.client._http
        self.player = bridge.spotify
        bridge.client._http = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    async def answer(self, request):
        if request.url.host == "accounts.spotify.com":
            self.handed_out += 1
            return httpx.Response(200, json={"access_token": f"new-{self.handed_out}", "expires_in": 3600})
        if request.headers["Authorization"].removeprefix("Bearer ") not in self.valid:
            self.refused += 1
            return httpx.Response(401, json={})
        return self.player.act(request.url.path.removeprefix("/v1"), request)


@pytest.fixture
async def made(monkeypatch):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    await bridge.start()
    bridge.accounts = Accounts(bridge)
    return bridge


async def test_a_command_gets_a_new_token_and_is_carried_out_once(made):
    before = len(made.spotify.moves)
    await made.client.request("POST", "/me/player/next", expected_statuses={204})
    assert len(made.spotify.moves) == before + 1
    assert (made.accounts.refused, made.accounts.handed_out) == (1, 1)
    await made.client.playback_state()
    assert (made.accounts.refused, made.accounts.handed_out) == (1, 1)


async def test_a_new_token_that_is_refused_too_ends_it(made):
    made.accounts.valid = set()
    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError):
            await made.client.playback_state()
    # The first request twice, the others once, and no flood of new tokens.
    assert (made.accounts.refused, made.accounts.handed_out) == (4, 1)


async def test_later_it_is_tried_again(made, monkeypatch):
    made.accounts.valid = {"new-2"}
    with pytest.raises(httpx.HTTPStatusError):
        await made.client.playback_state()
    monkeypatch.setattr(spotify_module, "NEW_TOKEN_SECONDS", 0.0)
    assert await made.client.playback_state() is not None


async def test_requests_at_the_same_time_all_recover(made):
    made.accounts.valid = {f"new-{number}" for number in range(1, 9)}
    answers = await asyncio.gather(*(made.client.playback_state() for _ in range(4)))
    assert None not in answers
