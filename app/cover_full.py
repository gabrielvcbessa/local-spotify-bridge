"""The light of a cover over the whole glass: an option beside the light at the bottom (cover_light.py).

`make_small(cover)` returns a soft picture of 233 x 233, half the size of the round glass. Nothing in it is finer
than 20 px, so the device enlarges it to 466 x 466 bilinearly. The device also multiplies it by the edge of the
glass (groove, hairline, black rim), which is the same for every cover.

This file can be replaced as a whole. The rest of the bridge uses only RECIPE_VERSION, SMALL and make_small(cover).
Any change to the picture needs a new RECIPE_VERSION.

FIELD   The colours of the cover, each where it is on the cover: five colours, and each of 9 x 9 fields takes the
        one with most weight in it. They are deepened and blurred together.
DEEP    Inside the ring the colour is dark but not grey, and a place without colour is darker still. So the words
        on it keep a contrast of more than 7:1.
FOOT    Below the words the light rises: it still comes from below.
RING    The last 22 px carry the colour brightly, less above than below.
PEARL   A cover without real colour is champagne at the foot and silver at the top.
LEVEL   A dark place of the cover gives less light: a black cover with neon is black with neon.
"""

import math

from PIL import Image, ImageFilter

RECIPE_VERSION = "10"
SMALL = 233

N, C = 466, 233.0  # The glass, and its centre.
K, GRID, BLUR = (
    5,
    9,
    11,
)  # Colours; fields per side; blur of the fields in pixels of the small picture.
DEEP_LO, DEEP_HI = 0.010, 0.040  # Luminance (linear) at the centre, and at radius 200.
DEEP_GREY = (
    0.40  # A colourless place has only this share of it: grey at 4 % looks like a grey screen.
)
FOOT_FROM, FOOT_TO, FOOT_Y = (
    100,
    236,
    0.34,
)  # The light from below: from here to here under the centre, luminance.
RING_FROM, RING_TO, RING_Y = 208.0, 225.0, 0.30
TOP_SHARE = 0.55  # The ring above the centre has this share of the ring below.
LEVEL_MIN = 0.35
PEARL_LO, PEARL_HI = 0.57, 0.70  # Up to this colour all pearl, and from this one no pearl.
PEARL_WARM, PEARL_COOL = (1.00, 0.86, 0.70), (0.80, 0.88, 1.00)


def s2l(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def l2s(c):
    c = min(1.0, max(0.0, c))
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


S2L = [s2l(i / 255) for i in range(256)]
L2S = [int(round(l2s(i / 4095) * 255)) for i in range(4096)]


def lum(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def sstep(a, b, x):
    t = min(1.0, max(0.0, (x - a) / (b - a)))
    return t * t * (3 - 2 * t)


def _data(im):
    raw = im.tobytes()
    return list(zip(raw[0::3], raw[1::3], raw[2::3]))


def fields(cover):
    """-> (GRID x GRID list of (pure colour (linear, max 1), level 0..1, how coloured 0..1), colour measure)."""
    n = 54
    px = _data(cover.resize((n, n), Image.BOX))
    wt = []
    for c in px:
        mx = max(c)
        wt.append(0.04 + ((mx - min(c)) / mx) ** 1.5 * (mx / 255.0) if mx else 0.04)
    i0 = max(range(len(px)), key=lambda i: wt[i])
    cen = [px[i0]]
    dmin = [(c[0] - cen[0][0]) ** 2 + (c[1] - cen[0][1]) ** 2 + (c[2] - cen[0][2]) ** 2 for c in px]
    while len(cen) < K:
        q = px[max(range(len(px)), key=lambda i: dmin[i] * (0.3 + wt[i]))]
        cen.append(q)
        for j, c in enumerate(px):
            d = (c[0] - q[0]) ** 2 + (c[1] - q[1]) ** 2 + (c[2] - q[2]) ** 2
            if d < dmin[j]:
                dmin[j] = d
    lab = [0] * len(px)
    for _ in range(6):
        acc = [[0.0, 0.0, 0.0, 0.0] for _ in cen]
        for j, c in enumerate(px):
            b = 0
            bd = 1e18
            for k, q in enumerate(cen):
                d = (c[0] - q[0]) ** 2 + (c[1] - q[1]) ** 2 + (c[2] - q[2]) ** 2
                if d < bd:
                    bd = d
                    b = k
            lab[j] = b
            a = acc[b]
            w = wt[j]
            a[0] += c[0] * w
            a[1] += c[1] * w
            a[2] += c[2] * w
            a[3] += w
        cen = [(a[0] / a[3], a[1] / a[3], a[2] / a[3]) if a[3] else q for a, q in zip(acc, cen)]
    cells = []
    sats = []
    s = n // GRID
    for gy in range(GRID):
        for gx in range(GRID):
            vote = [0.0] * K
            for y in range(gy * s, gy * s + s):
                for x in range(gx * s, gx * s + s):
                    vote[lab[y * n + x]] += wt[y * n + x]
            c = cen[max(range(K), key=lambda i: vote[i])]
            lin = [S2L[int(min(255, max(0, v)))] for v in c]
            mx = max(max(lin), 1e-4)
            sat = 1 - min(lin) / mx
            sats.append(sat)
            cells.append(
                (
                    [(v / mx) ** (1.0 + 0.6 * min(1.0, sat * 2.5)) for v in lin],
                    LEVEL_MIN + (1 - LEVEL_MIN) * min(1.0, mx**0.5 * 1.15),
                    min(1.0, sat * 1.6),
                )
            )
    q = sorted(sats)
    return cells, sum(q[-len(q) // 4 :]) / (len(q) // 4)


_T = []


def _target():
    """Luminance asked of each half-size pixel, once: (x, y, luminance)."""
    if not _T:
        for y in range(SMALL):
            for x in range(SMALL):
                dx, dy = x * 2 + 1 - C, y * 2 + 1 - C
                r = math.hypot(dx, dy)
                deep = DEEP_LO + (DEEP_HI - DEEP_LO) * sstep(40, 200, r)
                foot = FOOT_Y * sstep(FOOT_FROM, FOOT_TO, dy) ** 1.3 * (0.35 + 0.65 * (r / C) ** 2)
                ring = (
                    RING_Y
                    * sstep(RING_FROM, RING_TO, r)
                    * (TOP_SHARE + (1 - TOP_SHARE) * sstep(-140, 140, dy))
                )
                _T.append((x, y, deep, max(foot, ring) + 0.3 * min(foot, ring)))
    return _T


def make_small(cover):
    """cover: PIL image, any size -> PIL image 233 x 233 RGB: the soft picture that travels."""
    cover = cover.convert("RGB")
    if cover.size != (N, N):
        cover = cover.resize((N, N), Image.LANCZOS)
    cells, colour = fields(cover)
    p = 1 - sstep(PEARL_LO, PEARL_HI, colour)
    if p > 0:  # PEARL: champagne at the foot, silver at the top
        lo = min(c[1] for c in cells)
        hi = max(
            c[1] for c in cells
        )  # a grey cover has only its light and dark to be known by: spread them
        if hi - lo > 0.05:
            cells = [
                (
                    a,
                    LEVEL_MIN
                    + (1 - LEVEL_MIN) * (b - lo) / (hi - lo) * p
                    + (b - LEVEL_MIN) * (1 - p),
                    c,
                )
                for a, b, c in cells
            ]
        for i, (pure, lv, cs) in enumerate(cells):
            t = 1 - (i // GRID) / (GRID - 1.0)
            pe = [PEARL_WARM[j] * (1 - t) + PEARL_COOL[j] * t for j in range(3)]
            cells[i] = (
                [pure[j] * (1 - p) + pe[j] * p for j in range(3)],
                lv,
                cs * (1 - p),
            )  # the cover's own light and dark stay: two grey covers differ
    f = Image.new("RGB", (GRID, GRID))
    f.putdata([tuple(int(round(l2s(v * lv) * 255)) for v in pure) for pure, lv, cs in cells])
    h = SMALL
    f = f.resize((h, h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(BLUR))
    fp = f.load()
    g = Image.new("L", (GRID, GRID))
    g.putdata(
        [int(round(cs * 255)) for pure, lv, cs in cells]
    )  # how coloured each place is, apart from the colour itself:
    gp = (
        g.resize((h, h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(BLUR)).load()
    )  # two colours meeting must not read as grey between them
    out = Image.new("RGB", (h, h))
    op = out.load()
    for x, y, deep, bright in _target():
        a = fp[x, y]
        c = (S2L[a[0]], S2L[a[1]], S2L[a[2]])
        m = max(c[0], c[1], c[2], 1e-4)  # m carries the level, c / m the colour
        want = (deep * (DEEP_GREY + (1 - DEEP_GREY) * gp[x, y] / 255.0) + bright) * (
            0.25 + 0.75 * m
        )
        k = (
            min(want / max(lum(c) / m, 1e-4), 1.0) / m
        )  # the pure colour at the wanted luminance, never beyond full
        op[x, y] = (
            L2S[int(c[0] * k * 4095 + 0.5)],
            L2S[int(c[1] * k * 4095 + 0.5)],
            L2S[int(c[2] * k * 4095 + 0.5)],
        )
    return out
