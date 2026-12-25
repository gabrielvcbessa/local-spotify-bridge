"""Makes the four pictures of a song from its cover. Runs in a process of its own:

    python -m app.cover_worker < cover.jpg > bundle

The drawing is pure Python and would hold up every other request. A process can also be stopped when it
takes too long, a thread cannot. It gets no settings and no credentials, only the image.

A bundle is one JSON line that describes the pictures, followed by the JPEG files in the same order.
"""

import hashlib
import json
import os
import sys
from io import BytesIO

from PIL import Image, ImageFile

from .art import center_crop_square
from .cover_light import S2L, l2s, lum, make_light


# Pillow's default buffer is too small for a very busy cover at high quality.
ImageFile.MAXBLOCK = 2**20

# Part of every cache name. Change it with anything that changes a picture: rules, drawing or encoding.
RECIPE_VERSION = "7.1"
MAGIC = "cover-bundle-1"
SIZE = 466
HELD_LUMINANCE = 0.24

# (JPEG quality, chroma subsampling), best first. Busy covers take the first one that fits. The light
# never loses chroma resolution or much quality: it is dark and smooth, so blocks would show as bands.
COVER_STEPS = ((90, 0), (88, 2), (82, 2), (74, 2), (60, 2), (40, 2))
LIGHT_STEPS = ((98, 0), (95, 0), (92, 0))
GLOW_STEPS = ((95, 0),)
MAX_BYTES = {"cover": 90_000, "held": 50_000, "light": 40_000, "glow": 15_000}


class BadBundle(ValueError):
    """The data is damaged or belongs to another recipe."""


def held_down(cover: Image.Image) -> Image.Image:
    """The cover for a dark bedroom: the 97th percentile of its luminance is at most 0.24.

    The factor works on linear light, so the colours stay. A darker cover is not made brighter.
    """
    pixels = cover.tobytes()
    ordered = sorted(
        lum((S2L[pixels[i]], S2L[pixels[i + 1]], S2L[pixels[i + 2]])) for i in range(0, len(pixels), 3)
    )
    bright = ordered[int(len(ordered) * 0.97)]
    if bright <= HELD_LUMINANCE:
        return cover
    factor = HELD_LUMINANCE / bright
    return cover.point([round(l2s(S2L[i] * factor) * 255) for i in range(256)] * 3)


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


def make_bundle(raw: bytes, face: tuple[float, float, float, float] | None = None) -> bytes:
    """`face` is forehead to chin in fractions of the square cover. Nothing in the bridge finds it yet."""
    with Image.open(BytesIO(raw)) as image:
        cover = center_crop_square(image.convert("RGB"))
    if cover.size != (SIZE, SIZE):
        cover = cover.resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    result = make_light(cover, face)
    pictures = {
        "cover": (cover, COVER_STEPS),
        "held": (held_down(cover), COVER_STEPS),
        "light": (result.light, LIGHT_STEPS),
        "glow": (result.glow, GLOW_STEPS),
    }
    entries, payloads = [], []
    for name, (image, steps) in pictures.items():
        payload = encode(image, steps, MAX_BYTES[name])
        payloads.append(payload)
        entries.append(
            {
                "name": name,
                "width": image.width,
                "height": image.height,
                "bytes": len(payload),
                "version": hashlib.sha256(payload).hexdigest()[:16],
            }
        )
    header = {
        "format": MAGIC,
        "recipe": RECIPE_VERSION,
        "kind": result.kind,
        "reason": result.reason,
        "face": face is not None,
        "pictures": entries,
    }
    return json.dumps(header, separators=(",", ":")).encode() + b"\n" + b"".join(payloads)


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


def main() -> None:
    if hasattr(os, "nice"):
        os.nice(10)  # Commands from the knob go first.
    sys.stdout.buffer.write(make_bundle(sys.stdin.buffer.read()))


if __name__ == "__main__":
    main()
