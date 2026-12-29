"""What happened can be read afterwards: who pressed what, what Spotify was asked and said, and what the knob got."""

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import background, runtime
from app.journal import FILE_NAME, MOST_TEXT, MOST_WAITING, Journal, about, as_text, journal, without_secrets
from app.main import app
from app.store import TargetDevice
from slow_spotify import DEVICE, Bridge, SlowSpotify

FOREVER = (datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))


@pytest.fixture
def written(tmp_path):
    """The journal that the bridge uses, in a folder of its own."""
    journal.start(tmp_path / "journal", days=7, most_bytes=10_000_000)
    yield lambda **wanted: journal.read(*FOREVER, **wanted)
    journal.stop()


@pytest.fixture
def own(tmp_path):
    made = Journal()
    made.start(tmp_path / "journal", days=7, most_bytes=10_000_000)
    yield made
    made.stop()


async def bridge_with_phone(monkeypatch, gone=False):
    bridge = Bridge(monkeypatch, SlowSpotify(latency=0.0))
    act = bridge.spotify.act

    def answer(path, request):
        if gone and path == "/me/player/next":
            return httpx.Response(404, json={"error": {"status": 404, "reason": "NO_ACTIVE_DEVICE"}})
        if gone and path == "/me/player/devices":
            return httpx.Response(200, json={"devices": [DEVICE | {"is_active": False}]})
        return act(path, request)

    monkeypatch.setattr(bridge.spotify, "act", answer)
    monkeypatch.setattr(runtime.store, "get_target_device", lambda: TargetDevice(device_id="phone", device_name="Phone"))
    await bridge.start()
    return bridge


async def test_one_press_can_be_followed(monkeypatch, written):
    made = await bridge_with_phone(monkeypatch)
    await made.press("next")
    story = written(about_id="r1")
    steps = [entry["what"] for entry in story]
    assert steps[0] == "pressed" and story[0]["message"] == {"type": "next", "request_id": "r1"}
    request = next(entry for entry in story if entry.get("request") == "POST /me/player/next")
    assert (request["status"], "problem" in request) == (204, False)
    player = next(entry for entry in story if entry["what"] == "player")
    assert (player["now"]["song_id"], player["now"]["speaker"]) == ("b", "Speaker")
    answer = next(entry for entry in story if entry["what"] == "answer")
    assert answer["message"]["ok"] is True
    assert "timing" in steps and not [entry for entry in story if entry.get("problem")]


async def test_a_refusal_tells_who_refused_and_why(monkeypatch, written):
    """The case that nobody could explain afterwards: the chosen speaker was gone."""
    made = await bridge_with_phone(monkeypatch, gone=True)
    await made.press("next")
    story = written(about_id="r1", problems=True)
    asked = next(entry for entry in story if entry["what"] == "spotify")
    assert (asked["request"], asked["status"]) == ("POST /me/player/next", 404)
    assert asked["answer"]["error"]["reason"] == "NO_ACTIVE_DEVICE"
    failed = next(entry for entry in story if entry["what"] == "failed")
    assert (failed["type"], "target_not_found" in failed["error"]) == ("TargetNotReadyForLiveControl", True)
    assert next(entry for entry in story if entry["what"] == "answer")["message"]["error_envelope"]["code"] == "device_gone"
    speakers = written(what=["speakers"])[-1]["now"]
    assert [(speaker["name"], speaker["is_active"]) for speaker in speakers] == [("Speaker", False)]


async def test_music_that_moves_is_seen_once(monkeypatch, written):
    made = await bridge_with_phone(monkeypatch)
    state = made.broker.current_state
    before = len(written(what=["player"]))
    for _ in range(3):
        await made.broker.publish_if_changed(state.model_copy(update={"device_id": "mac", "device_name": "Mac"}))
    moved = written(what=["player"])[before:]
    assert [entry["now"]["speaker"] for entry in moved] == ["Mac"]


def test_a_choice_is_kept_with_the_one_before(monkeypatch, tmp_path, written):
    store = type(runtime.store)(runtime.settings.model_copy(update={"data_path": str(tmp_path / "state.json")}))
    for _ in range(2):
        store.set_target_device(TargetDevice(device_id="mac"))
    assert [entry["speaker"]["device_id"] for entry in written(what=["chosen"])] == ["mac"]


@pytest.mark.parametrize(
    "value",
    [
        {"wifi_password": "hidden1"},
        {"a": [{"refresh_token": "hidden1"}]},
        {"api_key": "hidden1", "wifi_psk": "hidden1"},
        "Authorization: Bearer hidden1abcdef",
        "https://x/callback?code=hidden1&state=hidden1",
        "grant refresh_token=hidden1 was refused",
    ],
)
def test_secrets_stay_out(value):
    assert "hidden1" not in json.dumps(without_secrets(value))


def test_a_long_text_is_cut_and_a_plain_one_is_kept():
    assert len(without_secrets("a" * 100_000)) < MOST_TEXT + 50
    assert without_secrets({"error": "404 status code: gone", "n": 3}) == {"error": "404 status code: gone", "n": 3}


def test_old_hours_go_and_new_ones_stay(own):
    folder = own._folder
    folder.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    for days in (9, 6, 0):
        (folder / f"{(now - timedelta(days=days)).strftime(FILE_NAME)}.jsonl").write_text("{}\n")
    (folder / "notes.jsonl").write_text("mine")
    own._clean()
    assert [(now - hour).days for hour, _ in own.files()] == [6, 0]
    assert (folder / "notes.jsonl").exists()


def test_the_oldest_goes_when_it_takes_too_much_room(own):
    own._folder.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    for hours in (3, 2, 1):
        (own._folder / f"{(now - timedelta(hours=hours)).strftime(FILE_NAME)}.jsonl").write_text("x" * 1000)
    own._most_bytes = 2500
    own._clean()
    assert len(own.files()) == 2


def test_it_is_still_there_after_a_restart(own, tmp_path):
    own.record("pressed", message={"type": "next"})
    own.stop()
    later = Journal()
    later.start(tmp_path / "journal", days=7, most_bytes=10_000_000)
    assert [entry["what"] for entry in later.read(*FOREVER)] == ["pressed"]
    later.stop()


def test_a_line_that_was_cut_off_does_not_hide_the_others(own):
    own.record("one")
    own._write()
    with own.files()[0][1].open("a") as file:
        file.write('{"at": "20')
        file.write("\n")
    own.record("two")
    assert [entry["what"] for entry in own.read(*FOREVER)] == ["one", "two"]


def test_nothing_that_is_recorded_can_stop_a_command(own):
    class Odd:
        def __str__(self):
            raise RuntimeError

    own.record("odd", value=Odd())
    own._folder = own._folder / "a file" / "in the way"
    own._folder.parent.write_text("") if own._folder.parent.parent.exists() else None
    for _ in range(MOST_WAITING + 10):
        own.record("many")
    own._write()


def test_it_can_be_off(tmp_path):
    made = Journal()
    made.start(tmp_path / "journal", days=0, most_bytes=1000)
    made.record("one")
    made.stop()
    assert not (tmp_path / "journal").exists()


def test_a_warning_of_the_bridge_goes_in_with_its_place(written):
    log = logging.getLogger("app.test")
    logging.getLogger("app").addHandler(background.warnings_to_journal)
    try:
        try:
            raise RuntimeError("broken")
        except RuntimeError:
            log.exception("It went wrong")
    finally:
        logging.getLogger("app").removeHandler(background.warnings_to_journal)
    entry = written(what=["warning"])[0]
    assert (entry["text"], "RuntimeError: broken" in entry["where"]) == ("It went wrong", True)


@pytest.fixture
def web(monkeypatch, written):
    monkeypatch.setattr(runtime.settings, "bridge_api_key", "")
    return TestClient(app)


def test_it_is_read_by_http(web):
    token = about.set("knob-1")
    journal.record("pressed", message={"type": "next"})
    about.reset(token)
    journal.record("spotify", problem=True, request="POST /me/player/next", status=404)
    text = web.get("/v1/debug/journal").text.splitlines()
    assert len(text) == 2 and "[knob-1]" in text[0] and " ! spotify" in text[1]
    assert web.get("/v1/debug/journal", params={"problems": True}).text.count("\n") == 1
    entries = web.get("/v1/debug/journal", params={"form": "json", "about": "knob-1"}).json()["entries"]
    assert [entry["what"] for entry in entries] == ["pressed"]
    assert web.get("/v1/debug/journal", params={"contains": "404"}).text.count("\n") == 1
    assert web.get("/v1/debug/journal", params={"until": "2001-01-01T00:00"}).text == ""


def test_it_needs_the_key(web, monkeypatch):
    monkeypatch.setattr("app.security.configured_api_key", lambda *_: "k")
    assert web.get("/v1/debug/journal").status_code == 401


def test_changes_and_failures_by_http_are_kept_without_the_query(web, written):
    web.get("/v1/nothing?code=hidden1")
    web.post("/v1/control/volume", json={"volume_percent": 900})
    web.get("/health/live")
    kept = [(entry["method"], entry["path"], entry["status"]) for entry in written(what=["http"])]
    assert kept == [("GET", "/v1/nothing", 404), ("POST", "/v1/control/volume", 422)]
    assert not [entry for entry in written() if "hidden1" in json.dumps(entry)]


def test_a_line_for_people():
    entry = {"at": "2026-12-29T13:20:17.828+00:00", "what": "spotify", "about": "r1", "problem": True, "status": 404}
    assert as_text(entry, UTC) == "29 Dec 13:20:17.828 ! spotify      [r1] status=404"
