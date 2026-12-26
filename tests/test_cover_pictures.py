import asyncio
import io
import json
import os
import socket
import threading
from pathlib import Path

import pytest
import synthetic_covers
import uvicorn
from fastapi.testclient import TestClient

from app import cover_pictures as module
from app import main, runtime
from app.config import Settings
from app.cover_light import TILE
from app.cover_pictures import CoverPictures, PicturesUnavailable
from app.cover_process import CoverProcess
from app.cover_worker import RECIPE_VERSION, make_bundle, read_bundle
from app.image_fetch import ImageUnavailable
from app.models import PlaybackSnapshot


ONE, TWO, THREE, FOUR = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


def jpeg(draw):
    output = io.BytesIO()
    draw().save(output, "JPEG", quality=95)
    return output.getvalue()


BUNDLE = make_bundle(jpeg(synthetic_covers.black))


class Bench:
    """CoverPictures with a counted fetch and worker."""

    def __init__(self, folder, *, worker=None, fetch_error=None, **settings):
        self.fetched, self.made, self.now = [], 0, 0.0
        self.slow = self.slower = None
        self.fetch_error, self.worker = fetch_error, worker
        self.settings = Settings(DATA_PATH=str(folder / "state.json"), _env_file=None, **settings)
        self.restart()

    def restart(self):
        self.pictures = CoverPictures(self.settings, self.fetch, worker=self, clock=lambda: self.now)

    async def fetch(self, url):
        self.fetched.append(url)
        if self.fetch_error:
            raise self.fetch_error
        return b"cover"

    # What the pictures use of CoverProcess.
    running, starts, peak_megabytes = True, 1, 50

    def warm(self):
        pass

    async def stop(self):
        pass

    async def draw(self, raw, timeout, show):
        self.made += 1
        await asyncio.sleep(0.01)
        if self.slow:  # `full` is done, and the others only when the test says so.
            header, files = read_bundle(BUNDLE)
            entries = {entry["name"]: entry for entry in header["pictures"]}
            show(entries["full"], files["full"], None)
            await self.slow.wait()
            if self.slower:  # Then the kind and `light`.
                show(entries["light"], files["light"], header["kind"])
                await self.slower.wait()
        return await self.worker(raw, timeout) if self.worker else BUNDLE


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


def song(current, following=None, previous=None):
    def track(image_id):
        return {"album_art_id": image_id, "album_art_url": f"https://i.scdn.co/image/{image_id}"} if image_id else None

    return PlaybackSnapshot(
        is_playing=True,
        album_art_id=current,
        album_art_url=f"https://i.scdn.co/image/{current}" if current else None,
        next_track=track(following),
        previous_track=track(previous),
    )


async def ahead(bench):
    while bench.pictures._tasks:
        await asyncio.wait(list(bench.pictures._tasks.values()))
        await asyncio.sleep(0)


async def test_neighbours_are_prepared_in_order_and_kept_on_disk(bench):
    bench.pictures.prepare(song(ONE, TWO, THREE))
    await ahead(bench)
    assert [url[-40:] for url in bench.fetched] == [ONE, TWO, THREE]
    assert bench.pictures.state_of(TWO) == "ready"

    bench.restart()
    assert (await bench.pictures.get(TWO)).image_id == TWO
    assert bench.made == 3


async def until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.001)


async def test_a_new_state_replaces_the_waiting_covers(bench):
    bench.pictures.prepare(song(ONE, TWO, THREE))
    await until(lambda: bench.made)
    bench.pictures.prepare(song(FOUR, ONE))
    await ahead(bench)
    # The new song did not wait for the cover in work, which was then made again. TWO and THREE never were.
    assert [url[-40:] for url in bench.fetched] == [ONE, FOUR, ONE]


async def test_the_current_song_does_not_wait_for_a_neighbour(bench):
    bench.pictures.prepare(song(ONE, TWO))
    await bench.pictures.get(ONE)
    bench.slow = asyncio.Event()
    neighbour = asyncio.create_task(bench.pictures.get(TWO))  # Somebody waits for this one.
    await until(lambda: bench.made == 2)

    bench.pictures.prepare(song(THREE, TWO))
    assert await asyncio.wait_for(bench.pictures.picture(THREE, "full"), 2)
    bench.slow.set()
    assert (await neighbour).image_id == TWO
    assert [url[-40:] for url in bench.fetched] == [ONE, TWO, THREE, TWO]
    assert bench.pictures.state_of(THREE) == "ready"


async def test_a_song_that_becomes_the_current_one_is_not_started_again(bench):
    bench.pictures.prepare(song(ONE, TWO))
    await bench.pictures.get(ONE)
    await until(lambda: bench.made == 2)
    bench.pictures.prepare(song(TWO, THREE, ONE))
    await ahead(bench)
    assert [url[-40:] for url in bench.fetched] == [ONE, TWO, THREE]


async def test_the_current_song_does_not_wait_for_a_slow_download(bench, monkeypatch):
    fetch, stuck = bench.fetch, asyncio.Event()

    async def slow(url):
        data = await fetch(url)
        if url.endswith(ONE):
            await stuck.wait()
        return data

    monkeypatch.setattr(bench.pictures, "_fetch", slow)
    bench.pictures.prepare(song(ONE))
    await until(lambda: bench.fetched)
    bench.pictures.prepare(song(TWO))
    assert (await asyncio.wait_for(bench.pictures.get(TWO), 2)).image_id == TWO
    await ahead(bench)
    assert [url[-40:] for url in bench.fetched] == [ONE, TWO]  # ONE is no neighbour any more.
    assert bench.pictures._parts == {}


async def test_many_changes_in_a_row_end_with_the_last_song(bench):
    ids = [f"{number:040d}" for number in range(12)]
    for number, image_id in enumerate(ids):
        around = ids[number - 1] if number else None
        bench.pictures.prepare(song(image_id, ids[(number + 1) % 12], around))
        await asyncio.sleep(0.004 * (number % 4))
    assert (await asyncio.wait_for(bench.pictures.get(ids[-1]), 2)).image_id == ids[-1]
    await ahead(bench)
    assert all(bench.pictures.state_of(image_id) == "ready" for image_id in (ids[-1], ids[-2], ids[0]))
    assert (bench.pictures._working, bench.pictures._waiting, bench.pictures._parts) == (None, {}, {})


async def test_requests_at_the_same_time_share_the_work(bench):
    songs = await asyncio.gather(*(bench.pictures.get(ONE) for _ in range(5)))
    assert bench.made == 1
    assert len({id(item) for item in songs}) == 1


async def test_a_caller_that_leaves_does_not_stop_the_work(bench):
    caller = asyncio.create_task(bench.pictures.get(ONE))
    await asyncio.sleep(0)
    caller.cancel()
    assert (await bench.pictures.get(ONE)).image_id == ONE
    assert bench.made == 1


async def test_a_picture_is_handed_out_before_the_others_are_done(bench):
    bench.slow = asyncio.Event()
    told = []

    async def ready(image_id):
        told.append(image_id)

    bench.pictures.set_ready_handler(ready)
    description = asyncio.create_task(bench.pictures.get(ONE))
    early, tile = (asyncio.create_task(bench.pictures.picture(ONE, name)) for name in ("full", "tile"))
    (entry, payload), kind = await asyncio.wait_for(early, 2)
    assert (payload, kind) == (read_bundle(BUNDLE)[1]["full"], None)
    assert await asyncio.wait_for(bench.pictures.picture(ONE, "full"), 2) == ((entry, payload), None)

    # Nobody is told that the song is ready, and who needs all of it still waits.
    assert (bench.pictures.state_of(ONE), told) == ("preparing", [])
    await asyncio.sleep(0.02)
    assert not description.done() and not tile.done()

    bench.slow.set()
    assert (await description).picture("full") == (entry, payload)
    header = (await description).header
    assert await tile == ((await description).picture("tile"), header["kind"])
    assert (bench.pictures.state_of(ONE), told, bench.made) == ("ready", [ONE], 1)
    assert (bench.pictures._parts, bench.pictures._next_part) == ({}, {})


async def test_a_cover_that_fails_in_the_middle_keeps_no_pictures(tmp_path):
    async def worker(raw, timeout):
        raise PicturesUnavailable("Making the pictures took too long.", status_code=503)

    bench = Bench(tmp_path, worker=worker)
    bench.slow = asyncio.Event()
    waiting = asyncio.create_task(bench.pictures.picture(ONE, "tile"))
    assert await asyncio.wait_for(bench.pictures.picture(ONE, "full"), 2)
    bench.slow.set()
    with pytest.raises(PicturesUnavailable, match="too long"):
        await waiting
    for name in ("full", "tile"):
        with pytest.raises(PicturesUnavailable):
            await bench.pictures.picture(ONE, name)
    assert bench.pictures.state_of(ONE) == "failed"
    assert bench.pictures._parts == {}


async def test_a_caller_that_leaves_one_picture_does_not_stop_the_work(bench):
    caller = asyncio.create_task(bench.pictures.picture(ONE, "tile"))
    await until(lambda: bench.made)
    caller.cancel()
    assert (await bench.pictures.get(ONE)).image_id == ONE
    assert bench.made == 1


async def test_a_cover_that_is_being_stored_survives_the_next_one(bench, monkeypatch):
    replace, go_on = Path.replace, threading.Event()

    def slow(path, target):
        if path.name.startswith(ONE):
            assert go_on.wait(5)
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", slow)
    first = asyncio.create_task(bench.pictures.get(ONE))
    folder = bench.pictures._root
    await until(lambda: list(folder.glob(f"{ONE}*.tmp")))
    left_over = folder / "other.tmp"  # From a bridge that was stopped in the middle, long ago.
    left_over.write_bytes(b"half")
    os.utime(left_over, (1, 1))
    try:
        await bench.pictures.get(TWO)
    finally:
        go_on.set()
    await first
    assert sorted(path.name[:40] for path in folder.iterdir()) == sorted([ONE, TWO])


async def test_requests_leave_nothing_behind(tmp_path):
    bench = Bench(tmp_path)
    await bench.pictures.get(ONE)
    for _ in range(3):
        assert await bench.pictures.picture(ONE, "full")
    bench.fetch_error = ImageUnavailable(404)
    for image_id in ("short", TWO, TWO):
        with pytest.raises(PicturesUnavailable):
            await bench.pictures.picture(image_id, "full")
    bench.settings.cover_pictures_enabled = False
    with pytest.raises(PicturesUnavailable):
        await bench.pictures.picture(THREE, "full")
    assert (bench.pictures._next_part, bench.pictures._parts, bench.pictures._tasks) == ({}, {}, {})


async def test_a_failure_is_remembered_for_a_minute(tmp_path):
    bench = Bench(tmp_path, fetch_error=ImageUnavailable(404))
    for _ in range(2):
        with pytest.raises(PicturesUnavailable) as caught:
            await bench.pictures.get(ONE)
        assert caught.value.status_code == 404
    assert len(bench.fetched) == 1
    assert bench.pictures.state_of(ONE) == "failed"

    bench.now, bench.fetch_error = 61, None
    await bench.pictures.get(ONE)
    assert bench.pictures.state_of(ONE) == "ready"


async def test_one_bad_cover_does_not_stop_the_next(tmp_path):
    async def worker(raw, timeout):
        return b"rubbish" if bench.made == 1 else BUNDLE

    bench = Bench(tmp_path, worker=worker)
    bench.pictures.prepare(song(ONE, TWO))
    await ahead(bench)
    assert (bench.pictures.state_of(ONE), bench.pictures.state_of(TWO)) == ("failed", "ready")


async def test_too_many_waiting_covers_are_refused(bench):
    tasks = [asyncio.create_task(bench.pictures.get(f"{number:040d}")) for number in range(module.MAX_WAITING)]
    await asyncio.sleep(0)
    with pytest.raises(PicturesUnavailable) as caught:
        await bench.pictures.get(ONE)
    assert caught.value.status_code == 503
    await asyncio.gather(*tasks)


async def test_the_current_song_goes_first_when_others_wait(bench):
    others = [f"{number:040d}" for number in range(module.MAX_WAITING)]
    tasks = [asyncio.create_task(bench.pictures.get(image_id)) for image_id in others]
    await until(lambda: bench.made)

    bench.pictures.prepare(song(ONE, TWO))
    await asyncio.gather(*tasks)

    order = [url[-40:] for url in bench.fetched]
    assert order.index(ONE) <= 2  # Only a cover that was already in work comes before.
    assert order.index(TWO) == order.index(ONE) + 1
    assert set(order) == {ONE, TWO, *others}


async def test_the_knob_may_ask_for_its_song_when_others_wait(bench):
    tasks = [asyncio.create_task(bench.pictures.get(f"{number:040d}")) for number in range(module.MAX_WAITING)]
    await asyncio.sleep(0)
    bench.pictures.prepare(song(ONE))
    assert (await bench.pictures.get(ONE)).image_id == ONE
    await asyncio.gather(*tasks)


async def test_going_back_at_once_still_makes_the_cover(bench):
    bench.pictures.prepare(song(ONE, TWO))
    await until(lambda: bench.made)
    bench.pictures.prepare(song(THREE))
    bench.pictures.prepare(song(TWO))
    await ahead(bench)
    assert bench.pictures.state_of(TWO) == "ready"
    assert THREE not in [url[-40:] for url in bench.fetched]


async def test_a_worker_that_cannot_start_is_a_remembered_failure(tmp_path, monkeypatch):
    async def cannot_start(*_args, **_options):
        raise OSError("no more processes")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cannot_start)
    bench = Bench(tmp_path)
    bench.pictures = CoverPictures(bench.settings, bench.fetch, worker=CoverProcess(), clock=lambda: bench.now)
    for _ in range(5):
        bench.pictures.prepare(song(ONE))
        await until(lambda: bench.pictures.state_of(ONE) == "failed")
        await asyncio.sleep(0.01)
    assert len(bench.fetched) == 1
    with pytest.raises(PicturesUnavailable) as caught:
        await bench.pictures.get(ONE)
    assert caught.value.status_code == 503
    await bench.pictures.stop()


async def test_a_failed_download_is_tried_again_and_announced(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "RETRY_AFTER_SECONDS", 0.05)
    bench = Bench(tmp_path, fetch_error=ImageUnavailable(500))
    told = []

    async def ready(image_id):
        told.append((image_id, bench.pictures.state_of(image_id)))

    bench.pictures.set_ready_handler(ready)
    bench.pictures.prepare(song(ONE))
    await until(lambda: told)
    assert told == [(ONE, "failed")]
    bench.fetch_error = None
    await until(lambda: len(told) == 2)
    assert told[1] == (ONE, "ready")


async def test_the_pauses_grow_and_end_with_the_song(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "RETRY_AFTER_SECONDS", 0.02)
    bench = Bench(tmp_path, fetch_error=ImageUnavailable(404))
    bench.pictures.prepare(song(ONE))
    await asyncio.sleep(0.4)
    count = len(bench.fetched)
    assert 3 <= count <= 5  # After 0.02, 0.04, 0.08 and 0.16 s.
    bench.pictures.prepare(song(None))
    await asyncio.sleep(0.4)
    assert len(bench.fetched) == count


async def test_status_survives_files_that_disappear(bench, monkeypatch):
    await bench.pictures.get(ONE)
    await bench.pictures.get(TWO)
    stat = Path.stat

    def gone(path, **options):
        if path.name.startswith(ONE):
            raise FileNotFoundError(path)
        return stat(path, **options)

    monkeypatch.setattr(Path, "stat", gone)
    assert (bench.pictures.status()["files"], bench.pictures.status()["bytes"]) == (1, len(BUNDLE))


async def test_a_folder_without_access_is_like_an_empty_one(bench, monkeypatch):
    def denied(*_args, **_options):
        raise PermissionError

    monkeypatch.setattr(Path, "exists", denied)
    monkeypatch.setattr(Path, "iterdir", denied)
    assert bench.pictures.state_of(ONE) == "preparing"
    assert bench.pictures.status()["files"] == 0


async def test_the_disk_cache_is_bounded_and_forgets_other_recipes(tmp_path):
    bench = Bench(tmp_path, COVER_PICTURES_CACHE_MAX_BYTES=int(len(BUNDLE) * 2.5))
    folder = tmp_path / "cover-pictures"
    folder.mkdir()
    (folder / f"{FOUR}.0.1.bundle").write_bytes(b"old recipe")
    for image_id in (ONE, TWO, THREE):
        await bench.pictures.get(image_id)
        await asyncio.sleep(0.02)
    assert {path.name for path in folder.iterdir()} == {f"{name}.{RECIPE_VERSION}.bundle" for name in (TWO, THREE)}


async def test_covers_of_the_recipe_before_get_the_new_picture_by_themselves(bench, tmp_path):
    folder = tmp_path / "cover-pictures"
    folder.mkdir()
    old = folder / f"{ONE}.9.120-2.bundle"
    old.write_bytes(BUNDLE)
    assert bench.pictures.state_of(ONE) == "preparing"
    bench.pictures.prepare(song(ONE))
    assert "full" in (await bench.pictures.get(ONE)).description()["pictures"]
    assert (bench.made, bench.pictures.state_of(ONE), old.exists()) == (1, "ready", False)


async def test_a_damaged_file_is_made_again(bench, tmp_path):
    await bench.pictures.get(ONE)
    next((tmp_path / "cover-pictures").iterdir()).write_bytes(BUNDLE[:-5])
    bench.restart()
    await bench.pictures.get(ONE)
    assert bench.made == 2


async def test_a_full_disk_does_not_cost_the_pictures(bench, tmp_path):
    (tmp_path / "cover-pictures").write_text("in the way")
    assert (await bench.pictures.get(ONE)).files["cover"]


async def test_stop_ends_the_work(bench):
    bench.pictures.prepare(song(ONE, TWO))
    await until(lambda: bench.made)
    await bench.pictures.stop()
    assert bench.made <= 1
    assert bench.pictures._tasks == {}


# -- Endpoints


@pytest.fixture
async def connection(bench, monkeypatch):
    """One connection to the real server, as the knob has it."""
    monkeypatch.setattr(runtime, "cover_pictures", bench.pictures)
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", log_level="warning"))
    serving = asyncio.create_task(server.serve([listener]))
    await until(lambda: server.started)
    reader, writer = await asyncio.open_connection(*listener.getsockname())

    async def ask(path, **headers):
        lines = [f"GET {path} HTTP/1.1", "Host: bridge", *(f"{name.replace('_', '-')}: {value}" for name, value in headers.items())]
        writer.write("\r\n".join([*lines, "", ""]).encode())
        async with asyncio.timeout(3):
            status, *found = (await reader.readuntil(b"\r\n\r\n")).decode().strip().split("\r\n")
            answer = {name.lower(): value for name, value in (line.split(": ", 1) for line in found)}
            code = int(status.split()[1])
            body = await reader.readexactly(int(answer["content-length"])) if code != 304 else b""
        assert answer.get("connection") != "close"
        return code, answer, body

    yield ask
    writer.close()
    server.should_exit = True
    await serving


async def test_one_connection_serves_early_pictures_with_the_kind_as_soon_as_it_is_known(bench, connection):
    bench.slow, bench.slower = asyncio.Event(), asyncio.Event()
    header, files = read_bundle(BUNDLE)
    full, light, tile = (f"/v1/knob/pictures/{ONE}/{name}.jpg" for name in ("full", "light", "tile"))

    code, answer, body = await connection(full)
    assert (code, body, "x-picture-kind" in answer) == (200, files["full"], False)
    bench.slow.set()
    for path, name in ((light, "light"), (full, "full")):  # Now `full` has it as well.
        code, answer, body = await connection(path)
        assert (code, body, answer["x-picture-kind"]) == (200, files[name], header["kind"])
    assert bench.pictures.state_of(ONE) == "preparing"
    bench.slower.set()
    code, answer, body = await connection(tile)
    assert (code, body, answer["x-picture-kind"]) == (200, files["tile"], header["kind"])

    code, answer, _ = await connection(tile, If_None_Match=answer["etag"])
    assert (code, answer["x-picture-kind"]) == (304, header["kind"])
    assert (await connection(f"/v1/knob/pictures/{ONE}/other.jpg"))[0] == 404
    code, _, body = await connection(f"/v1/knob/pictures/{ONE}.json")
    assert (code, json.loads(body)["kind"]) == (200, header["kind"])




@pytest.fixture
def client(bench, monkeypatch):
    monkeypatch.setattr(runtime, "cover_pictures", bench.pictures)
    return TestClient(main.app)


def test_the_description_leads_to_every_picture(client):
    answer = client.get(f"/v1/knob/pictures/{ONE}.json")
    body = answer.json()
    assert len(answer.content) < 1400
    assert (body["image_id"], body["kind"], body["recipe"], body["face"]) == (ONE, read_bundle(BUNDLE)[0]["kind"], RECIPE_VERSION, False)
    sizes = {name: (item["width"], item["height"]) for name, item in body["pictures"].items()}
    assert sizes == {"cover": (466, 466), "held": (466, 466), "light": (466, 232), "glow": (466, 232), "tile": (TILE, TILE), "full": (233, 233)}
    for item in body["pictures"].values():
        picture = client.get(item["path"])
        assert picture.headers["content-type"] == "image/jpeg"
        assert len(picture.content) == item["bytes"] == int(picture.headers["content-length"])
        assert picture.headers["etag"] == f'"{item["version"]}"'
        assert "immutable" in picture.headers["cache-control"]
    assert sum(item["bytes"] for item in body["pictures"].values()) == body["total_bytes"]


def test_a_known_picture_is_not_sent_again(client):
    for path in (f"/v1/knob/pictures/{ONE}.json", f"/v1/knob/pictures/{ONE}/light.jpg"):
        etag = client.get(path).headers["etag"]
        assert not etag.startswith("W/")
        again = client.get(path, headers={"If-None-Match": f'"other", {etag}'})
        assert (again.status_code, again.content, again.headers["etag"]) == (304, b"", etag)


def test_an_address_without_the_right_version_is_checked_every_time(client):
    for query in ("", "?v=0000"):
        answer = client.get(f"/v1/knob/pictures/{ONE}/glow.jpg{query}")
        assert (answer.status_code, answer.headers["cache-control"]) == (200, "public, no-cache")


@pytest.mark.parametrize("path", ["x.json", "..%2f..%2fetc%2fpasswd.json", f"{ONE}/other.jpg", "a.b.c.d.e.f.json"])
def test_unknown_names_are_not_found(client, bench, path):
    assert client.get(f"/v1/knob/pictures/{path}").status_code == 404
    assert bench.fetched == []


def test_a_failure_is_not_cached_by_the_device(client, bench):
    bench.fetch_error = ImageUnavailable()
    answer = client.get(f"/v1/knob/pictures/{ONE}.json")
    assert (answer.status_code, answer.headers["cache-control"], answer.headers["retry-after"]) == (502, "no-store", "60")


def test_a_worker_that_cannot_start_is_no_server_error(client, bench):
    async def cannot_start(*_):
        raise OSError("no more processes")

    bench.worker = cannot_start
    answer = client.get(f"/v1/knob/pictures/{ONE}.json")
    assert (answer.status_code, answer.headers["retry-after"]) == (503, "60")


def test_switched_off(client, bench):
    bench.settings.cover_pictures_enabled = False
    assert client.get(f"/v1/knob/pictures/{ONE}.json").status_code == 404
    bench.pictures.prepare(song(ONE))
    assert bench.fetched == []


def test_a_cancelled_song_never_gets_the_turn(bench):
    async def scenario():
        pictures, loop = bench.pictures, asyncio.get_running_loop()
        cancelled, alive = loop.create_future(), loop.create_future()
        cancelled.cancel()
        pictures._waiting = {ONE: cancelled, TWO: alive}
        pictures._give_turn()
        assert alive.done()
        assert pictures._working == TWO
        assert not pictures._waiting

    asyncio.run(scenario())
