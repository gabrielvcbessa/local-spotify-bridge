"""Makes the pictures of a song from its cover. Runs in a process of its own:

    python -m app.cover_worker < cover.jpg > bundle
    python -m app.cover_worker --serve

The second form stays, and makes one cover after another; see `serve`. The drawing is pure Python and would hold up every other request. A process can also be stopped when it
takes too long, a thread cannot. It gets no settings and no credentials, only the image.

A bundle is one JSON line that describes the pictures, followed by the JPEG files in the same order.
"""

import hashlib
import json
import os
import sys
from collections.abc import Callable, Iterator
from io import BytesIO
from typing import Any, BinaryIO

from PIL import Image, ImageFile

from . import cover_full, cover_light
from .crop import center_crop_square


# Pillow's default buffer is too small for a very busy cover at high quality.
ImageFile.MAXBLOCK = 2**20

# Part of every cache name: the two drawings, and a number for anything in this file that changes a picture.
RECIPE_VERSION = f"{cover_light.RECIPE_VERSION}-{cover_full.RECIPE_VERSION}-2"
MAGIC = "cover-bundle-1"
SIZE = 466
LIGHT_SIZE = (466, 232)
HELD_LUMINANCE = 0.24

# (JPEG quality, chroma subsampling), best first. Busy covers take the first one that fits. The light
# never loses chroma resolution or much quality: it is dark and smooth, so blocks would show as bands.
COVER_STEPS = ((90, 0), (88, 2), (82, 2), (74, 2), (60, 2), (40, 2))
LIGHT_STEPS = ((98, 0), (95, 0), (92, 0))
GLOW_STEPS = LIGHT_STEPS  # The same picture, for a device that asks for the glow alone.
TILE_STEPS = ((95, 0), (90, 0), (80, 0), (70, 2), (40, 2))
FULL_STEPS = ((95, 0), (92, 0), (88, 0))
MAX_BYTES = {"cover": 85_000, "held": 45_000, "light": 35_000, "glow": 35_000, "tile": 20_000, "full": 18_000}


class BadBundle(ValueError):
    """The data is damaged or belongs to another recipe."""


def _to_linear(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _to_srgb(value: float) -> float:
    return value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


LINEAR = [_to_linear(level / 255) for level in range(256)]


def luminances(image: Image.Image) -> list[float]:
    data = image.tobytes()
    return [
        0.2126 * LINEAR[data[i]] + 0.7152 * LINEAR[data[i + 1]] + 0.0722 * LINEAR[data[i + 2]]
        for i in range(0, len(data), 3)
    ]


def held_down(cover: Image.Image) -> Image.Image:
    """The cover for a dark bedroom: the 97th percentile of its luminance is at most 0.24.

    The factor works on linear light, so the colours stay. A darker cover is not made brighter.
    """
    ordered = sorted(luminances(cover))
    bright = ordered[int(len(ordered) * 0.97)]
    if bright <= HELD_LUMINANCE:
        return cover
    factor = HELD_LUMINANCE / bright
    return cover.point([round(_to_srgb(level * factor) * 255) for level in LINEAR] * 3)


def encode(image: Image.Image, steps: tuple[tuple[int, int], ...], max_bytes: int) -> bytes:
    """A baseline JPEG, which every small decoder can read."""
    payload = b""
    for quality, subsampling in steps:
        output = BytesIO()
        image.save(output, "JPEG", quality=quality, subsampling=subsampling, optimize=True)
        payload = output.getvalue()
        if len(payload) <= max_bytes:
            break
    return payload


Picture = tuple[dict[str, Any], bytes]


def _check(image: Image.Image, size: tuple[int, int]) -> None:
    if image.size != size or image.mode != "RGB":
        raise ValueError(f"The drawing gave {image.mode} {image.size}, not RGB {size}.")


def draw(raw: bytes, face: tuple[float, float, float, float] | None = None) -> Iterator[Picture | dict]:
    """Each picture as soon as it is done, and once, as soon as it is known, the kind of the cover.

    `full` comes first: it is quick, and a device that shows it needs nothing else for a new song.
    """
    with Image.open(BytesIO(raw)) as image:
        cover = center_crop_square(image.convert("RGB"))
    if cover.size != (SIZE, SIZE):
        cover = cover.resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    about: dict[str, Any] = {}

    def full() -> dict[str, tuple[Image.Image, tuple]]:
        light = cover_full.make_small(cover)
        _check(light, (cover_full.SMALL, cover_full.SMALL))
        return {"full": (light, FULL_STEPS)}

    def lights() -> dict[str, tuple[Image.Image, tuple]]:
        result = cover_light.make_light(cover, face)
        _check(result.light, LIGHT_SIZE)
        _check(result.glow, LIGHT_SIZE)
        _check(result.tile, (cover_light.TILE, cover_light.TILE))
        # The device knows three kinds. Which band the drawing took is in the reason.
        about["kind"] = result.kind if result.kind in ("tile", "glow") else "band"
        about["reason"] = result.reason
        return {"light": (result.light, LIGHT_STEPS), "glow": (result.glow, GLOW_STEPS), "tile": (result.tile, TILE_STEPS)}

    steps: list[Callable[[], dict[str, tuple[Image.Image, tuple]]]] = [
        full,
        lambda: {"cover": (cover, COVER_STEPS)},
        lights,
        lambda: {"held": (held_down(cover), COVER_STEPS)},
    ]
    for make in steps:
        unknown = not about
        images = make()
        if unknown and about:
            yield about | {"face": face is not None}
        for name, (image, qualities) in images.items():
            payload = encode(image, qualities, MAX_BYTES[name])
            yield (
                {
                    "name": name,
                    "width": image.width,
                    "height": image.height,
                    "bytes": len(payload),
                    "version": hashlib.sha256(payload).hexdigest()[:16],
                },
                payload,
            )


def pack_bundle(about: dict[str, Any], pictures: dict[str, Picture]) -> bytes:
    ordered = [pictures[name] for name in MAX_BYTES]
    header = {
        "format": MAGIC,
        "recipe": RECIPE_VERSION,
        "kind": about["kind"],
        "reason": about["reason"],
        "face": about["face"],
        "pictures": [entry for entry, _ in ordered],
    }
    return json.dumps(header, separators=(",", ":")).encode() + b"\n" + b"".join(payload for _, payload in ordered)


def make_bundle(raw: bytes, face: tuple[float, float, float, float] | None = None) -> bytes:
    """`face` is forehead to chin in fractions of the square cover. Nothing in the bridge finds it yet."""
    pictures: dict[str, Picture] = {}
    about: dict[str, Any] = {}
    for item in draw(raw, face):
        if isinstance(item, dict):
            about = item
        else:
            pictures[item[0]["name"]] = item
    return pack_bundle(about, pictures)


def read_bundle(data: bytes) -> tuple[dict, dict[str, bytes]]:
    """The description and the JPEG files. Raises BadBundle for anything incomplete."""
    line, _, rest = data.partition(b"\n")
    try:
        header = json.loads(line)
        if header["format"] != MAGIC or header["recipe"] != RECIPE_VERSION:
            raise BadBundle("another recipe")
        pictures, start = {}, 0
        for entry in header["pictures"]:
            payload = rest[start : start + entry["bytes"]]
            if hashlib.sha256(payload).hexdigest()[:16] != entry["version"]:
                raise BadBundle("damaged picture")
            pictures[entry["name"]] = payload
            start += entry["bytes"]
        if set(pictures) != set(MAX_BYTES) or start != len(rest):
            raise BadBundle("incomplete")
    except (KeyError, TypeError, ValueError) as exc:
        raise BadBundle(str(exc)) from exc
    return header, pictures


def peak_megabytes() -> int:
    """The most memory that this process ever held."""
    try:
        import resource
    except ImportError:  # Not on Windows.
        return 0
    unit = 2**20 if sys.platform == "darwin" else 2**10
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // unit


def serve(requests: BinaryIO, answers: BinaryIO) -> None:
    """One cover after another, until `requests` ends.

    A request is a JSON line with `bytes`, and then the image. The answer is a JSON line for each
    picture, each followed by its file, a line with `about` as soon as the kind is known, and at the end a line
    with `peak_mb`, which also has `error` when the cover cannot be drawn.
    """

    def say(line: dict[str, Any], payload: bytes = b"") -> None:
        answers.write(json.dumps(line, separators=(",", ":")).encode() + b"\n" + payload)
        answers.flush()

    Image.preinit()
    cover_full.warm_up()
    cover_light.warm_up()
    while line := requests.readline():
        request = json.loads(line)
        raw = requests.read(request["bytes"])
        try:
            for item in draw(raw):
                if isinstance(item, dict):
                    say({"about": item})
                else:
                    say(*item)
            say({"peak_mb": peak_megabytes()})
        except Exception as exc:  # This cover cannot be drawn. The next one can.
            say({"error": f"{type(exc).__name__}: {exc}"[:300], "peak_mb": peak_megabytes()})


def main() -> None:
    if hasattr(os, "nice"):
        os.nice(10)  # Commands from the knob go first.
    if "--serve" in sys.argv[1:]:
        serve(sys.stdin.buffer, sys.stdout.buffer)
    else:
        sys.stdout.buffer.write(make_bundle(sys.stdin.buffer.read()))


if __name__ == "__main__":
    main()
