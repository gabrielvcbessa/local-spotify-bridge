"""The process that draws, with the real drawing in it."""

import asyncio
import io
import json
import os
import signal
import time

import pytest
import synthetic_covers

from app import cover_process as module
from app.cover_process import CoverProcess, PicturesUnavailable
from app.cover_worker import MAX_BYTES, make_bundle, read_bundle, serve


def jpeg(draw):
    output = io.BytesIO()
    draw().save(output, "JPEG", quality=95)
    return output.getvalue()


DISC, BLACK = jpeg(synthetic_covers.disc), jpeg(synthetic_covers.black)


@pytest.fixture
async def process():
    process = CoverProcess()
    yield process
    await process.stop()
    assert not process.running


async def draw(process, raw, timeout=30, show=lambda *_: None):
    return await process.draw(raw, timeout, show)


async def pid(process):
    return (await process._starting).process.pid


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def alive(number):
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    return True


async def test_one_process_makes_the_same_pictures_for_one_cover_after_another(process):
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticking = asyncio.create_task(tick())
    for raw in (DISC, BLACK, DISC):
        assert await draw(process, raw) == make_bundle(raw)
    ticking.cancel()
    assert process.starts == 1
    assert 10 < process.peak_megabytes < module.MAX_MEGABYTES
    assert ticks >= 15  # The event loop went on meanwhile.


async def test_a_broken_image_costs_only_itself(process, caplog):
    for raw in (b"no image", b""):
        with pytest.raises(PicturesUnavailable, match="could not be made"):
            await draw(process, raw)
    assert "UnidentifiedImageError" in caplog.text
    assert await draw(process, BLACK) == make_bundle(BLACK)
    assert process.starts == 1


async def test_it_is_killed_at_the_time_limit(process):
    await draw(process, BLACK)
    number = await pid(process)
    started = time.monotonic()
    with pytest.raises(PicturesUnavailable, match="too long") as caught:
        await draw(process, DISC, timeout=0.03)
    assert (caught.value.status_code, time.monotonic() - started < 2) == (503, True)
    await until(lambda: not alive(number))
    assert await draw(process, DISC) == make_bundle(DISC)
    assert process.starts == 2


async def test_a_process_that_hangs_is_replaced(process):
    process.warm()
    number = await pid(process)
    os.kill(number, signal.SIGSTOP)
    with pytest.raises(PicturesUnavailable, match="too long"):
        await draw(process, BLACK, timeout=0.3)
    await until(lambda: not alive(number))
    assert await draw(process, BLACK)


async def test_a_process_that_died_while_nobody_looked_is_replaced_without_a_failure(process):
    await draw(process, BLACK)
    number = await pid(process)
    os.kill(number, signal.SIGKILL)
    await asyncio.sleep(0.05)
    assert await draw(process, DISC) == make_bundle(DISC)
    assert process.starts == 2


async def test_a_cover_that_kills_every_process_is_a_failure(process, monkeypatch):
    real = asyncio.create_subprocess_exec

    async def crashing(_python, *_command, **options):
        return await real("/bin/sh", "-c", "echo out of memory >&2; exit 1", **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", crashing)
    with pytest.raises(PicturesUnavailable, match="could not be made"):
        await draw(process, BLACK)
    assert process.starts == 2  # It gets one more, because the first may have ended before.


async def test_a_caller_that_is_cancelled_during_the_start_leaves_no_process_for_ever():
    process = CoverProcess(idle_seconds=0.2)
    task = asyncio.create_task(draw(process, DISC))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await until(lambda: not process.running)
    await process.stop()


async def test_a_start_that_hangs_is_given_up(process, monkeypatch):
    real, stuck = asyncio.create_subprocess_exec, asyncio.Event()

    async def slow(*command, **options):
        await stuck.wait()
        return await real(*command, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow)
    with pytest.raises(PicturesUnavailable, match="too long"):
        await draw(process, BLACK, timeout=0.05)
    assert not process.running
    stuck.set()
    assert await draw(process, BLACK) == make_bundle(BLACK)


@pytest.mark.parametrize("answer", ["nonsense", "[]", '{"name":"other","bytes":1}', '{"name":"full","bytes":99999999}', '{"peak_mb":1,"about":{}}'])
async def test_a_process_that_answers_nonsense_is_a_failure(process, monkeypatch, answer):
    real = asyncio.create_subprocess_exec

    async def odd(_python, *_command, **options):
        return await real("/bin/sh", "-c", f"echo '{answer}'; sleep 5", **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", odd)
    with pytest.raises(PicturesUnavailable, match="could not be made"):
        await draw(process, BLACK, timeout=3)


async def test_a_caller_that_is_cancelled_leaves_a_clean_process(process):
    await draw(process, BLACK)
    number = await pid(process)
    task = asyncio.create_task(draw(process, DISC))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await draw(process, BLACK) == make_bundle(BLACK)
    await until(lambda: not alive(number))


@pytest.mark.parametrize("limit", ["MAX_COVERS", "MAX_MEGABYTES"])
async def test_a_process_that_grew_or_worked_for_long_is_replaced(process, monkeypatch, limit):
    monkeypatch.setattr(module, limit, 1)
    await draw(process, BLACK)
    assert not process.running
    await draw(process, BLACK)
    assert process.starts == 2


async def test_it_ends_after_a_long_time_without_a_cover():
    process = CoverProcess(idle_seconds=0.1)
    process.warm()
    number = await pid(process)
    await until(lambda: not process.running)
    await until(lambda: not alive(number))
    # A cover that takes longer than that is no idle time.
    assert await draw(process, DISC)
    await process.stop()


async def test_it_ends_with_the_bridge(process):
    process.warm()
    worker = await process._starting
    worker.process.stdin.close()
    await asyncio.wait_for(worker.process.wait(), 5)


async def test_stop_does_not_spin_when_a_process_has_just_ended(process):
    ended = asyncio.get_running_loop().create_future()
    ended.set_result(None)
    process._ending.add(ended)
    ended.add_done_callback(process._ending.discard)  # Runs only when stop() gives way to the event loop.
    await process.stop()
    assert not process._ending


async def test_it_gets_no_credentials(process, monkeypatch):
    seen = {}

    async def spy(*_args, **options):
        seen.update(options["env"])
        raise OSError

    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "hidden")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    for _ in range(2):
        with pytest.raises(OSError):
            await draw(process, b"")
    assert set(seen) <= {"PATH", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}


def test_the_pictures_come_one_by_one_and_full_is_the_first():
    answers = io.BytesIO()
    serve(io.BytesIO(json.dumps({"bytes": len(BLACK)}).encode() + b"\n" + BLACK), answers)
    answers.seek(0)
    header, files = read_bundle(make_bundle(BLACK))
    names = []
    while "peak_mb" not in (line := json.loads(answers.readline())):
        if "about" in line:
            names.append(line["about"]["kind"])
            continue
        names.append(line["name"])
        assert answers.read(line["bytes"]) == files[line["name"]]
    assert names == ["full", "cover", header["kind"], "light", "glow", "tile", "held"]
    assert set(names) == {header["kind"], *MAX_BYTES}


async def test_the_kind_comes_with_every_picture_after_it_is_known(process):
    kinds = {}
    data = await draw(process, DISC, show=lambda entry, _, kind: kinds.update({entry["name"]: kind}))
    kind = read_bundle(data)[0]["kind"]
    assert kinds == {"full": None, "cover": None} | dict.fromkeys(("light", "glow", "tile", "held"), kind)
