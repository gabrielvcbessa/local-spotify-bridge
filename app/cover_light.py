"""The light at the bottom of the glass, made of an album cover: the cover itself, a little out of focus.

`make_light(cover, face=None)` returns a 466 x 232 RGB picture, black outside the light, whose last row is the last
row of the round glass, and one small square:

light   the picture. `glow` is the same one: an older device asks for the glow alone, a newer one may ask for either
tile    the whole cover, small and held to a brightness. Only a device with that older choice asks for it

This file can be replaced as a whole. The rest of the bridge uses only RECIPE_VERSION, TILE, warm_up() and
make_light(cover, face=None), whose result has `light`, `glow`, `tile`, `kind` and `reason`. Any change to a
picture needs a new RECIPE_VERSION, because finished pictures are cached. cover_worker.py runs it in a
process of its own, so it may block.

THE RULES. They are the same for every cover, so that nothing but the picture changes from song to song.
SIZE    Every cover is drawn 300 px wide, and the glass shows the same part of it: from a quarter of its height
        to nearly three quarters.
BLUR    A share of the cover's width. At 1 % people and shapes are clear and small lettering is nearly gone. No
        title stands on this picture, so it may be sharper than the one over the whole glass.
EDGE    Toward its edge the light no longer follows the light and dark of the cover, only its colour. So it ends at
        the same place for a black cover and for a white one: otherwise the light looks smaller for some songs.
AMOUNT  The mean luminance of the cover counts as 1: every cover gives about the same light.
HUE     Black has no colour. It borrows the colour round about, where the coloured places count most.
PEARL   What has no colour at all is champagne at the foot and silver above.
"""

import math
from collections import namedtuple

from PIL import Image

from .cover_blur import L2S, S2L, blur, colour_about, l2s, lum, numbers, planes, sstep

Light = namedtuple("Light", "light glow tile kind reason")

W, H, CX = 466, 232, 232.5
DEPTH, WIDE = 24.0, 1.04  # d = distance from the bottom point, a little wider than tall
E_FULL, E_END, E_POW = 20.0, 226.0, 1.3  # exposure: full to d 20, black at d 226
SIZE, FOOT = 300, 0.72  # the width at which every cover is drawn; this much of its height is at the last row
BLUR = 0.01  # of the width of the cover
HUE_FROM, EVEN_FROM = (80, 165), (70, 165)  # d: from here to there the colour round about, and the even light, take over
LEVEL = 0.155  # the luminance of the mean of a cover, at full exposure
MOST, LEAST = 1.9, 0.16  # how far a place goes above the mean (soft), and what black keeps
Y_MAX = 0.46
SAT = 1.25
TEXT_Y, TEXT_CAP = 76, 0.02  # above picture row 76 (screen y 310) luminance stays under 0.02: the artist line keeps 12:1
PEARL_WARM, PEARL_COOL = (1.00, 0.86, 0.70), (0.80, 0.88, 1.00)
PEARL_SHARE, PEARL_SAT = 0.6, (0.06, 0.22)
TILE = 120  # The side of the tile in pixels.
TILE_MEAN, TILE_P98 = 0.30, 0.75  # a light cover is held to these (linear luminance)
RECIPE_VERSION = f"10.{TILE}"

_GEO = []


def _geo():
    """What depends only on the place, once, for the places that are lit."""
    if not _GEO:
        top, left = int(FOOT * SIZE) - H, (W - SIZE) // 2
        for y in range(H):
            cap = TEXT_CAP * math.exp(max(0.0, y - TEXT_Y) / 22.0)
            row = min(SIZE - 1, max(0, y + top)) * SIZE
            for x in range(W):
                d = max(0.0, math.hypot((x - CX) / WIDE, (H - 0.5 - y) + DEPTH) - DEPTH)
                e = sstep(E_END, E_FULL, d) ** E_POW
                if e <= 0:
                    continue
                t = sstep(40, 170, d)
                pearl = [PEARL_WARM[j] * (1 - t) + PEARL_COOL[j] * t for j in range(3)]
                k = 1 / lum(*pearl)
                _GEO.append(
                    (
                        (y * W + x) * 3,
                        row + min(SIZE - 1, max(0, x - left)),
                        e,
                        sstep(*HUE_FROM, d),
                        sstep(*EVEN_FROM, d),
                        cap if cap < 1 else 0.0,
                        (pearl[0] * k, pearl[1] * k, pearl[2] * k),
                    )
                )
    return _GEO


def warm_up():
    """What the first picture would have to compute for all that follow."""
    _geo()


def _draw(cover):
    rgb = planes(cover.resize((SIZE, SIZE), Image.Resampling.LANCZOS))
    hue = [
        numbers(p.resize((SIZE, SIZE), Image.Resampling.BILINEAR)) for p in colour_about(rgb, SIZE * 0.1, 60)
    ]
    near = [numbers(blur(p, SIZE * BLUR)) for p in rgb]
    geo = _geo()
    # The colour round about counts by the luminance of the place, and a little more, which is all that black has.
    about = sum(lum(near[0][c], near[1][c], near[2][c]) for _, c, *_ in geo[::7]) / len(geo[::7])
    own = 0.05 * about + 0.002
    places = []
    total = weight = 0.0
    for at, c, e, far, _, _, _ in geo:
        r, g, b = max(0.0, near[0][c]), max(0.0, near[1][c]), max(0.0, near[2][c])
        k = lum(r, g, b) * far + own
        r = max(1e-9, r * (1 - far) + hue[0][c] * k)
        g = max(1e-9, g * (1 - far) + hue[1][c] * k)
        b = max(1e-9, b * (1 - far) + hue[2][c] * k)
        m = max(r, g, b, 1e-6)
        r, g, b = (r / m) ** SAT * m, (g / m) ** SAT * m, (b / m) ** SAT * m
        y = lum(r, g, b) + 1e-6
        total += y * e
        weight += e
        places.append((r, g, b, y))
    mean = total / weight
    tanh = math.tanh
    out = bytearray(W * H * 3)
    for (at, _, e, _, even, cap, pearl), (r, g, b, y) in zip(geo, places):
        level = LEAST + (1 - LEAST) * MOST * tanh(y / mean / MOST)
        want = LEVEL * e * (level * (1 - even) + even)
        want = Y_MAX * tanh(want / Y_MAX)
        if cap:
            want = cap * tanh(want / cap)
        grey = PEARL_SHARE * (1 - sstep(*PEARL_SAT, 1 - min(r, g, b) / max(r, g, b)))
        k = (1 - grey) / y
        r, g, b = r * k + pearl[0] * grey, g * k + pearl[1] * grey, b * k + pearl[2] * grey
        k = min(want, 1 / max(r, g, b)) * 4095
        out[at] = L2S[int(r * k + 0.5)]
        out[at + 1] = L2S[int(g * k + 0.5)]
        out[at + 2] = L2S[int(b * k + 0.5)]
    return Image.frombytes("RGB", (W, H), bytes(out))


def _tile(cover):
    """The whole cover, small. Square, without an edge."""
    t = cover.resize((TILE, TILE), Image.Resampling.LANCZOS)
    raw = t.tobytes()
    ys = sorted(lum(S2L[r], S2L[g], S2L[b]) for r, g, b in zip(raw[0::3], raw[1::3], raw[2::3]))
    k = min(1.0, TILE_MEAN / max(sum(ys) / len(ys), 1e-3), TILE_P98 / max(ys[int(len(ys) * 0.98)], 1e-3))
    if k < 0.99:
        t = t.point([int(round(l2s(S2L[i] * k) * 255)) for i in range(256)] * 3)
    return t


def make_light(cover, face=None):
    """cover: PIL image. `face` is not used: every cover is shown in the same way.

    The kind is `glow` for every cover: it tells the device that one picture is all there is, so it loads one, and
    keeps it on the glass while the loudness is turned.
    """
    cover = cover.convert("RGB")
    light = _draw(cover)
    return Light(light, light, _tile(cover), "glow", "the cover, 1 % out of focus")
