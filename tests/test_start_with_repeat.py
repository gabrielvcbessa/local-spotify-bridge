"""A playlist that ended starts again with repeat on, although Spotify locks repeat until the start has arrived."""

import asyncio

import pytest

from app import command_flow, runtime
from test_play_on_device import PLAYLIST, FakeSpotify, bridge, playing, refusal  # noqa: F401


class Speaker(FakeSpotify):
    def __init__(self, *answers):
        super().__init__([playing("kitchen", PLAYLIST)], player=(playing("kitchen", PLAYLIST),))
        self.answers = list(answers)

    async def set_repeat(self, mode, device_id=None):
        self.calls.append(("repeat", mode, device_id))
        error = self.answers.pop(0) if self.answers else None
        if error is not None:
            raise error


@pytest.fixture
def speaker(bridge, monkeypatch):  # noqa: F811
    monkeypatch.setattr(command_flow, "REPEAT_AFTER_START_PAUSES", (0.0, 0.01, 0.01, 0.01))
    monkeypatch.setattr(command_flow.RepeatWish, "now", None)
    return lambda *answers: bridge(Speaker(*answers))[0]


def press(**fields):
    return command_flow.handle_mqtt_command({"type": "select_source", "request_id": "r", "uri": PLAYLIST} | fields)


async def wishes_are_done():
    for _ in range(200):
        if command_flow.RepeatWish.now is None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("still trying")


def repeats(client):
    return [call for call in client.calls if call[0] == "repeat"]


async def test_the_playlist_starts_and_then_repeats(speaker):
    client = speaker()
    result = await press(repeat="context")
    await wishes_are_done()
    assert result["ok"] is True
    assert client.calls == [("play", {"context_uri": PLAYLIST}, None), ("repeat", "context", None)]


async def test_a_lock_that_goes_late_is_waited_for(speaker):
    client = speaker(refusal(403, "Restriction violated"), refusal(403, "Restriction violated"))
    await press(repeat="context")
    await wishes_are_done()
    assert len(repeats(client)) == 3


async def test_a_lock_that_stays_is_not_asked_forever(speaker):
    client = speaker(*[refusal(403)] * 9)
    result = await press(repeat="context")
    await wishes_are_done()
    assert result["ok"] is True and len(repeats(client)) == 4


async def test_the_last_wish_counts(speaker, monkeypatch):
    client = speaker()
    monkeypatch.setattr(command_flow, "REPEAT_AFTER_START_PAUSES", (0.05,))
    await press(repeat="context")
    await command_flow.handle_mqtt_command({"type": "repeat_set", "request_id": "q", "mode": "off"})
    await asyncio.sleep(0.08)
    assert repeats(client) == [("repeat", "off", None)]


async def test_a_plain_start_leaves_repeat_alone(speaker):
    client = speaker()
    await press()
    await asyncio.sleep(0.03)
    assert repeats(client) == []


async def test_an_unknown_mode_starts_nothing(speaker):
    client = speaker()
    with pytest.raises(ValueError, match="repeat must be"):
        await press(repeat="yes")
    assert client.calls == []


async def test_a_refused_start_sets_nothing(speaker, monkeypatch):
    client = speaker()
    client.refusals = [refusal(403, "Restriction violated")]
    monkeypatch.setattr(runtime.broker, "current_state", None)
    with pytest.raises(Exception):  # noqa: B017
        await press(repeat="context")
    await asyncio.sleep(0.03)
    assert repeats(client) == []
