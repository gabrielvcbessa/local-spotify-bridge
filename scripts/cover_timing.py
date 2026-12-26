"""How long the pictures of a cover take on this machine. Asks nobody and stores nothing.

    python scripts/cover_timing.py
    docker exec -i <container> python - < scripts/cover_timing.py

It also runs in a container with an older version, which has only the first line of the result.
"""

import asyncio
import random
import statistics
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw


if __file__ != "<stdin>":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROUNDS = 7


def cover(seed: int) -> bytes:
    """A busy picture of overlapping discs, different for every seed."""
    dice = random.Random(seed)
    image = Image.new("RGB", (640, 640), tuple(dice.randrange(256) for _ in range(3)))
    pen = ImageDraw.Draw(image)
    for _ in range(60):
        x, y, radius = dice.randrange(640), dice.randrange(640), dice.randrange(10, 160)
        pen.ellipse((x - radius, y - radius, x + radius, y + radius), fill=tuple(dice.randrange(256) for _ in range(3)))
    output = BytesIO()
    image.save(output, "JPEG", quality=90)
    return output.getvalue()


def show(what: str, seconds: list[float]) -> None:
    print(f"{what:<34} median {statistics.median(seconds):6.2f} s   slowest {max(seconds):6.2f} s")


async def warm_process(covers: list[bytes]) -> None:
    from app.cover_process import CoverProcess

    process, times = CoverProcess(), {}
    try:
        await process.draw(covers[0], 120, lambda *_: None)
        for raw in covers:
            started = time.perf_counter()
            await process.draw(
                raw, 120, lambda entry, *_: times.setdefault(entry["name"], []).append(time.perf_counter() - started)
            )
        for name, seconds in times.items():
            show(f"warm process, until {name}", seconds)
        print(f"most memory of the process: {process.peak_megabytes} MB")
    finally:
        await process.stop()


def main() -> None:
    covers = [cover(seed) for seed in range(ROUNDS)]
    seconds = []
    for raw in covers:
        started = time.perf_counter()
        subprocess.run([sys.executable, "-m", "app.cover_worker"], input=raw, stdout=subprocess.DEVNULL, check=True)
        seconds.append(time.perf_counter() - started)
    show("a new process, all pictures", seconds)
    try:
        asyncio.run(warm_process(covers))
    except ModuleNotFoundError:
        print("This version has no warm process.")


if __name__ == "__main__":
    main()
