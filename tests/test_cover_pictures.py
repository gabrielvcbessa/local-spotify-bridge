import asyncio
import io
import time

import pytest
import synthetic_covers
from fastapi.testclient import TestClient

from app import cover_pictures as module
from app import main, runtime
from app.config import Settings
from app.cover_pictures import CoverPictures, PicturesUnavailable, run_worker
from app.cover_worker import RECIPE_VERSION, make_bundle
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
        self.fetch_error, self.worker = fetch_error, worker
        self.settings = Settings(DATA_PATH=str(folder / "state.json"), _env_file=None, **settings)
        self.restart()

    def restart(self):
        self.pictures = CoverPictures(self.settings, self.fetch, worker=self.work, clock=lambda: self.now)

    async def fetch(self, url):
        self.fetched.append(url)
        if self.fetch_error:
            raise self.fetch_error
        return b"cover"

    async def work(self, raw, timeout):
        self.made += 1
        await asyncio.sleep(0.01)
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
    await bench.pictures._ahead


async def test_the_real_worker_makes_the_same_pictures_in_a_process():
    raw = jpeg(synthetic_covers.disc)
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticking = asyncio.create_task(tick())
    data = await run_worker(raw, 30)
    ticking.cancel()

    assert data == make_bundle(raw)
    assert ticks >= 5  # The event loop went on meanwhile.


async def test_the_worker_is_stopped_at_the_time_limit():
    started = time.monotonic()
    with pytest.raises(PicturesUnavailable, match="too long"):
        await run_worker(jpeg(synthetic_covers.disc), 0.02)
    assert time.monotonic() - started < 2


async def test_the_worker_reports_a_broken_image():
    with pytest.raises(PicturesUnavailable, match="could not be made"):
        await run_worker(b"no image", 30)


async def test_the_worker_gets_no_credentials(monkeypatch):
    seen = {}

    async def spy(*_args, **options):
        seen.update(options["env"])
        raise OSError

    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "hidden")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    with pytest.raises(OSError):
        await run_worker(b"", 1)
    assert set(seen) <= {"PATH", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}


async def test_neighbours_are_prepared_in_order_and_kept_on_disk(bench):
    bench.pictures.prepare(song(ONE, TWO, THREE))
    await ahead(bench)
    assert [url[-40:] for url in bench.fetched] == [ONE, TWO, THREE]
    assert bench.pictures.state_of(TWO) == "ready"

    bench.restart()
    assert (await bench.pictures.get(TWO)).header["kind"] == "glow"
    assert bench.made == 3


async def test_a_new_state_replaces_the_waiting_covers(bench):
    bench.pictures.prepare(song(ONE, TWO, THREE))
    await asyncio.sleep(0.005)
    bench.pictures.prepare(song(FOUR, ONE))
    await ahead(bench)
    assert [url[-40:] for url in bench.fetched] == [ONE, FOUR]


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


async def test_the_disk_cache_is_bounded_and_forgets_other_recipes(tmp_path):
    bench = Bench(tmp_path, COVER_PICTURES_CACHE_MAX_BYTES=int(len(BUNDLE) * 2.5))
    folder = tmp_path / "cover-pictures"
    folder.mkdir()
    (folder / f"{FOUR}.0.1.bundle").write_bytes(b"old recipe")
    for image_id in (ONE, TWO, THREE):
        await bench.pictures.get(image_id)
        await asyncio.sleep(0.02)
    assert {path.name for path in folder.iterdir()} == {f"{name}.{RECIPE_VERSION}.bundle" for name in (TWO, THREE)}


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
    await asyncio.sleep(0.005)
    await bench.pictures.stop()
    assert bench.made <= 1
    assert bench.pictures._tasks == {}


# -- Endpoints


@pytest.fixture
def client(bench, monkeypatch):
    monkeypatch.setattr(runtime, "cover_pictures", bench.pictures)
    return TestClient(main.app)


def test_the_description_leads_to_every_picture(client):
    answer = client.get(f"/v1/knob/pictures/{ONE}.json")
    body = answer.json()
    assert len(answer.content) < 1000
    assert (body["image_id"], body["kind"], body["recipe"], body["face"]) == (ONE, "glow", RECIPE_VERSION, False)
    sizes = {name: (item["width"], item["height"]) for name, item in body["pictures"].items()}
    assert sizes == {"cover": (466, 466), "held": (466, 466), "light": (466, 232), "glow": (466, 232)}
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


def test_switched_off(client, bench):
    bench.settings.cover_pictures_enabled = False
    assert client.get(f"/v1/knob/pictures/{ONE}.json").status_code == 404
    bench.pictures.prepare(song(ONE))
    assert bench.fetched == []
