"""The light made of an album cover, and the recipe that chooses it without a person.

`make_light(cover, face=None)` returns two 466 x 232 RGB pictures, black outside the light, whose last row
is the last row of the round glass, and one small square:

light   what stands behind the words. For the kind `tile` a halo, otherwise a sharp band of the cover that
        dissolves into its own colours above
glow    the same light without a picture in it
tile    the whole cover, small and held to a brightness. Made for every cover; the device cuts the corners
        and puts it on the light. Only the kind `tile` needs it, the others may use it on their glow

This file can be replaced as a whole. The rest of the bridge uses only RECIPE_VERSION, TILE and
make_light(cover, face=None), whose result has `light`, `glow`, `tile`, `kind` and `reason`. Any change to a
picture needs a new RECIPE_VERSION, because finished pictures are cached. cover_worker.py runs it in a
process of its own, so it may block.

THE RULES, in the order they are tried
1 FLAT     Hardly any edge, or a thing on a plain ground that covers almost nothing -> glow.
2 ROUND    One round thing: a disc is set with its centre on the rim (a rising sun), rings with the centre
           below the rim (arcs, not an iris).
3 CALM?    A cover is calm when most of its cells hardly differ from their neighbours: flat colour, drawn
           shapes, a studio portrait. Only a calm cover is shown as a sharp band (rules 4 to 6). Every
           other cover -> tile, because any cut through people and lettering halves a face or a word.
4 FACE     Calm, and a face box is given: the face whole, 112 px tall, centred, chin on row 200.
5 FIGURE / FIELD   A thing on a plain ground is fitted whole from its top. A picture all over gives its
           richest band: a photograph smaller and read from above, a graphic larger.
6 LETTERS  A line of lettering must be clear and whole. The band moves or shrinks to make it so; when that
           cannot be -> tile, where every word is whole.
7 TILE     The whole cover, never cut or out of focus. It is not brought to an equal brightness, only held:
           mean luminance at most TILE_MEAN, 98th percentile at most TILE_P98.
8 MASSES   The colours of the cover as light, each in its place: five colours, and each of 8 x 5 fields takes
           the one with most weight in it. A vote, not an average, which would go brown. It is the halo and
           the glow of a tile.
  PEARL    A cover without real colour has no masses worth showing, only grey and brown patches. It gives one
           smooth light instead, champagne at the rim to silver above. In between the two are mixed, so a
           nearly grey cover does not jump. What counts is the most coloured quarter of the fields: a black
           cover with a little neon keeps its neon.
9 AMOUNT   Sharp pictures and glows are brought to the same felt brightness: a white cover is a soft pearl
           and a black one is not dead.

Known limits: only large, hard, two-tone lettering is found, so a calm cover with soft or small lettering can
be cut. A dark portrait becomes a glow.
"""

import math
from collections import namedtuple
from PIL import Image, ImageFilter

Light = namedtuple("Light", "light glow tile kind reason band felt")
SHARP_CALM = True  # False: every cover that is not flat becomes a tile (one look for all)

W, H, CX = 466, 232, 232.5
BW = 372  # a graphic cover is drawn this wide (0.8 of the glass)
BW_PHOTO = 300  # a photograph with no face box: more of it, smaller
BW_FIT = (232, 420)  # a thing on a plain ground is fitted between these
DEPTH, WIDE = 24.0, 1.04  # d = distance from the bottom point, a little wider than tall
E_FULL, E_END, E_POW = 20.0, 226.0, 1.3  # exposure: full to d 20, black at d 226
FOCUS = [(104, 0.0), (138, 3.5), (170, 11.0), (200, 34.0)]  # d -> blur radius
P95, P95_MAX = (
    0.38,
    0.46,
)  # 95th percentile of the band's luminance is exposed to 0.38; nothing above 0.46 (soft)
MEAN_MAX = 0.22
PEARL_WARM, PEARL_COOL = (1.00, 0.86, 0.70), (0.80, 0.88, 1.00)
GAIN_MAX = 3.2
FLOOR = 0.035
SAT_GLOW = 1.6
TEXT_Y, TEXT_CAP = (
    76,
    0.02,
)  # above picture row 76 (screen y 310) luminance stays under 0.02: the artist line keeps 12:1
FACE_PX, CHIN_ROW, BW_MIN = 112, 200, 260
FELT = 3000.0  # the amount of light of every picture: sum over pixels of  Y + 0.25 (max - min)  in linear light
FELT_TOL = 0.08  # ... within 8 %
LIFT = (0.2, 6.0)  # how far the exposure may be moved to get there
FLAT_DETAIL = 0.012  # rule 1: share of cells (64 x 64) with an edge stronger than 24/255
FLAT_MASS = 0.05  # rule 1: share of the cover that differs from a plain ground
GROUND = 0.07  # the border counts as one colour when its cells differ from their mean by less than this (of 255, average)
ROUND_MIN = 0.80  # rule 2: share of the variance inside the disc that the rings explain
RING_DROP = 0.45  # rule 2: rings: centre this much of the outer radius below the rim
TOP_ROW = 88  # rule 5: the top of the thing
LETTER_MIN = (
    0.045,
    0.20,
)  # rule 6: a line of lettering counts from this height and width (of the cover)
SHIFT = 60  # rule 6: how far the band may move to save a line
CALM = 0.65  # rule 3: share of calm cells from which a cover may be shown as a sharp band
TILE = 120  # The side of the tile in pixels. It is part of RECIPE_VERSION, so another size makes every picture again.
RECIPE_VERSION = f"9.{TILE}"
TILE_MEAN, TILE_P98 = 0.30, 0.75  # rule 7: a light cover is held to these (linear luminance)
HALO_FELT = 2400.0  # rule 7: the light under the tile (before the tile covers its middle)
MASS_K, MASS_GRID, MASS_BLUR = (
    5,
    (8, 5),
    18,
)  # rule 8: colours, fields, blur radius in picture pixels
PEARL_LO, PEARL_HI = 0.48, 0.62  # rule 8: up to this colour all pearl, and from this one no pearl
MASS_BOX = (
    33,
    44,
    400,
    188,
)  # rule 8: where the squeezed cover lies in the picture: x, row, width, height


def s2l(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def l2s(c):
    c = min(1.0, max(0.0, c))
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


S2L = [s2l(i / 255) for i in range(256)]


def lum(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def sstep(a, b, x):
    t = min(1.0, max(0.0, (x - a) / (b - a)))
    return t * t * (3 - 2 * t)


def dist(x, y):
    return max(0.0, math.hypot((x - CX) / WIDE, (H - 0.5 - y) + DEPTH) - DEPTH)


def _data(im):
    return list(
        (im.get_flattened_data if hasattr(im, "get_flattened_data") else im.getdata)()
    )  # Pillow old and new


def clamp(v, a, b):
    return a if v < a else b if v > b else v


def _cd(a, b):
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


# ---------------------------------------------------------------- reading the cover


def _read(cover):
    """What the rules need to know, from small copies of the cover."""
    n = 32
    t = cover.resize((n, n), Image.BOX)
    p = _data(t)

    def at(x, y):
        return p[y * n + x]

    ring = [
        at(x, y)
        for y in range(n)
        for x in range(n)
        if y < 2 or ((x < 2 or x >= n - 2) and y < 0.7 * n)
    ]  # top and sides: a bust stands on the bottom edge
    bg = [sum(c[j] for c in ring) / len(ring) for j in range(3)]
    spread = sum(_cd(c, bg) for c in ring) / len(ring) / 255
    plain = spread < GROUND
    g = cover.convert("L").resize((64, 64), Image.BOX)
    gp = _data(g)
    detail = (
        sum(
            1
            for y in range(63)
            for x in range(63)
            if abs(gp[y * 64 + x] - gp[y * 64 + x + 1]) > 24
            or abs(gp[y * 64 + x] - gp[y * 64 + x + 64]) > 24
        )
        / 3969.0
    )
    sal = []
    for y in range(n):
        for x in range(n):
            c = at(x, y)
            if plain:
                s = clamp((_cd(c, bg) / 255 - 0.10) / 0.22, 0, 1)
            else:
                e = max(_cd(c, at(min(n - 1, x + 1), y)), _cd(c, at(x, min(n - 1, y + 1)))) / 255
                s = clamp(e / 0.25, 0, 1) * 0.7 + 0.3 * (max(c) - min(c)) / 255
            sal.append(s)
    mass = sum(sal) / len(sal)

    def span(axis):  # where 6 % to 94 % of the mass lies
        m = (
            [sum(sal[y * n + x] for x in range(n)) for y in range(n)]
            if axis
            else [sum(sal[y * n + x] for y in range(n)) for x in range(n)]
        )
        tot = sum(m) or 1.0
        a = b = None
        acc = 0.0
        for i, v in enumerate(m):
            if a is None and acc + v >= 0.06 * tot:
                a = i
            acc += v
            if b is None and acc >= 0.94 * tot:
                b = i + 1
        if a is None or b is None:  # One single colour: there is no mass anywhere.
            return 0.0, 1.0
        return a / n, b / n

    q = {}
    for c in p:
        k = (c[0] >> 4, c[1] >> 4, c[2] >> 4)
        q[k] = q.get(k, 0) + 1
    graphic = sum(sorted(q.values(), reverse=True)[:6]) / len(p) >= 0.60
    c6 = _data(cover.resize((64, 64), Image.BOX))
    calm = 0
    for y in range(1, 63):
        for x in range(1, 63):
            a = c6[y * 64 + x]
            ok = True
            for b in (
                c6[y * 64 + x - 1],
                c6[y * 64 + x + 1],
                c6[y * 64 + x - 64],
                c6[y * 64 + x + 64],
            ):
                if abs(a[0] - b[0]) >= 10 or abs(a[1] - b[1]) >= 10 or abs(a[2] - b[2]) >= 10:
                    ok = False
                    break
            calm += ok
    return dict(
        n=n,
        sal=sal,
        plain=plain,
        spread=spread,
        detail=detail,
        mass=mass,
        xs=span(0),
        ys=span(1),
        graphic=graphic,
        calm=calm / 3844.0,
    )


def _letters(cover):
    """Large lettering: runs of rows with many hard edges in two tones, with quiet rows above and below.
    Lines closer than 4 % are one block.
    -> [(y0, y1, x0, x1)] as fractions. It does not read: small or soft lettering, and lettering over a busy photograph, are not found."""
    n = 96
    g = _data(cover.convert("L").resize((n, n), Image.BOX))
    rows = []
    for y in range(n):
        xs = [x for x in range(n - 1) if abs(g[y * n + x] - g[y * n + x + 1]) > 36]
        rows.append((len(xs), xs[0] if xs else 0, xs[-1] + 1 if xs else 0))
    runs = []
    y = 0
    while y < n:
        if rows[y][0] >= 4:
            a = y
            while y < n and (
                rows[y][0] >= 4 or (y + 1 < n and rows[y + 1][0] >= 4 and rows[y][0] >= 2)
            ):
                y += 1
            runs.append((a, y))
        else:
            y += 1
    groups = []  # lines closer than 4 rows belong together
    for r in runs:
        if groups and r[0] - groups[-1][-1][1] <= 4:
            groups[-1].append(r)
        else:
            groups.append([r])
    cand = []  # (a, b, the row above is quiet by definition, the row below too)
    for gr in groups:
        if len(gr) == 1:
            cand += (
                [(gr[0][0], gr[0][1], False, False)] if gr[0][1] - gr[0][0] <= 0.30 * n else []
            )  # one line is never taller than 30 % of the cover (rain, stripes and hatching are)
        elif gr[-1][1] - gr[0][0] <= 0.62 * n:
            cand.append((gr[0][0], gr[-1][1], False, False))  # a block that could be shown whole
        else:
            cand += [
                (r[0], r[1], i > 0, i < len(gr) - 1) for i, r in enumerate(gr)
            ]  # too tall: line by line
    out = []
    for a, b, qa, qb in cand:
        cnt = sorted(r[0] for r in rows[a:b] if r[0])
        med = cnt[len(cnt) // 2]
        q = max(2, 0.3 * med)
        x0 = min(r[1] for r in rows[a:b] if r[0])
        x1 = max(r[2] for r in rows[a:b])
        if not ((qa or a == 0 or rows[a - 1][0] <= q) and (qb or b == n or rows[b][0] <= q)):
            continue
        if not (0.03 * n <= b - a <= 0.62 * n and x1 - x0 >= 0.18 * n):
            continue
        v = sorted(g[yy * n + x] for yy in range(a, b) for x in range(x0, x1))
        lo, hi = v[len(v) // 10], v[len(v) * 9 // 10]
        two = sum(1 for t in v if t - lo < 30 or hi - t < 30) / len(
            v
        )  # ink and ground, little between
        if hi - lo >= 60 and (
            (med >= 9 and two >= 0.68)
            or (hi - lo >= 120 and two >= 0.90 and med >= 0.12 * (x1 - x0))
        ):
            out.append((a / n, b / n, x0 / n, x1 / n))
    return out


def _round(cover):
    """One round thing: the centre about which rings explain most of what there is.

    (score, cx, cy, outer radius, turns of the profile) in fractions; 2 turns or more = rings.
    """

    def score(p, n, cx, cy, rmax):
        bins = {}
        r2 = rmax * rmax
        for y in range(max(0, int(cy - rmax)), min(n, int(cy + rmax) + 1)):
            for x in range(max(0, int(cx - rmax)), min(n, int(cx + rmax) + 1)):
                dd = (x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2
                if dd <= r2:
                    bins.setdefault(int(math.sqrt(dd)), []).append(p[y * n + x])
        cells = [c for b in bins.values() for c in b]
        m = [sum(c[j] for c in cells) / len(cells) for j in range(3)]
        tot = sum((c[j] - m[j]) ** 2 for c in cells for j in range(3))
        within = 0.0
        prof = []
        for k in sorted(bins):
            b = bins[k]
            bm = [sum(c[j] for c in b) / len(b) for j in range(3)]
            prof.append((k, bm))
            within += sum((c[j] - bm[j]) ** 2 for c in b for j in range(3))
        if tot / len(cells) < 900:
            return 0.0, prof
        return 1 - within / tot, prof

    n = 32
    p = _data(cover.resize((n, n), Image.BOX))
    best = (0.0, 16, 16)
    for cy in range(7, 27):
        for cx in range(8, 25):
            s, _ = score(p, n, cx, cy, 12)
            if s > best[0]:
                best = (s, cx, cy)
    if best[0] < ROUND_MIN - 0.2:
        return (best[0], 0, 0, 0, 0)
    n2 = 64
    p2 = _data(cover.resize((n2, n2), Image.BOX))
    fine = (0.0, 0, 0, None)
    for cy in range(best[2] * 2 - 2, best[2] * 2 + 3):
        for cx in range(best[1] * 2 - 2, best[1] * 2 + 3):
            s, prof = score(p2, n2, cx, cy, 26)
            if s > fine[0]:
                fine = (s, cx, cy, prof)
    if fine[3] is None:
        return (0.0, 0, 0, 0, 0)
    prof = fine[3]
    edge = [prof[i][0] for i in range(1, len(prof)) if _cd(prof[i][1], prof[i - 1][1]) > 30]
    ys = [lum(m) for _, m in prof]
    turns = 0
    ref = ys[0]
    way = 0  # rings = how often the profile turns (by more than 16/255)
    for v in ys[1:]:
        if way >= 0 and v < ref - 16:
            turns += way > 0
            way = -1
            ref = v
        elif way <= 0 and v > ref + 16:
            turns += way < 0
            way = 1
            ref = v
        elif (way > 0 and v > ref) or (way < 0 and v < ref):
            ref = v
    return (fine[0], fine[1] / n2, fine[2] / n2, (edge[-1] / n2 if edge else 0.0), turns)


# ---------------------------------------------------------------- choosing the band


def _chord(row):
    """Half width of what is clearly seen on a picture row: inside the light (d < 138) and 8 px inside the round glass. 0 when nothing."""
    up = (H - 0.5 - row) + DEPTH
    r = 138 + DEPTH
    gy = row + 1.5
    g = 233 * 233 - gy * gy
    return (
        min(WIDE * math.sqrt(r * r - up * up), math.sqrt(g) - 8) if 0 < up < r and g > 64 else 0.0
    )


def _line_state(line, bw, top, px0):
    """'in' (clear and whole), 'out' (not there) or 'cut'."""
    y0, y1 = line[0] * bw - top, line[1] * bw - top
    x0, x1 = px0 + line[2] * bw, px0 + line[3] * bw
    if y1 < 66 or y0 > H - 2:
        return "out"
    if y0 >= 100 and y1 <= H - 5 and min(_chord(y0), _chord(y1)) >= max(CX - x0, x1 - CX):
        return "in"
    return "cut"


def _cuts(lines, bw, top, px0):
    return sum(
        1
        for line in lines
        if line[1] - line[0] >= LETTER_MIN[0]
        and line[3] - line[2] >= LETTER_MIN[1]
        and _line_state(line, bw, top, px0) == "cut"
    )


def _settle(lines, bw, top, px0, lo, hi):
    """Rule 6: the nearest top row within SHIFT at which no line is cut, or None."""
    for k in range(0, SHIFT + 1, 4):
        for t in (top - k, top + k):
            if lo <= t <= hi and _cuts(lines, bw, t, px0) == 0:
                return t
    return None


def _field_top(rd, bw, lines):
    """Rule 5: the band whose clearly lit window holds most of what there is to see; lettering that would be cut costs.
    A photograph is read from above (heads are high: rows count 1.4 at the top to 0.6 at the bottom) and may sit up to 48 rows low."""
    n = rd["n"]
    sal = rd["sal"]
    photo = not rd["graphic"]
    rows = [
        sum(sal[y * n + x] * (1 - abs(x - (n - 1) / 2) / n) for x in range(n))
        * ((1.4 - 0.8 * y / n) if photo else 1.0)
        for y in range(n)
    ]
    px0 = (W - bw) // 2
    best = None
    tot = sum(rows) or 1.0
    for top in range(-48 if photo else 0, bw - H + 1, 4):
        s = 0.0
        for y in range(n):
            r = (y + 0.5) / n * bw - top
            if 0 <= r < H:
                s += rows[y] * sstep(84, 128, r)
        s = (
            s / tot
            - 0.25 * (abs((top + 163.0) / bw - 0.42) if photo else abs(top + H / 2 - bw / 2) / bw)
            - 0.5 * _cuts(lines, bw, top, px0)
        )
        if best is None or s > best[0]:
            best = (s, top)
    return best[1]


def choose(cover, face=None):
    """-> (kind, reason, bw, top, px0). 'glow': no picture. 'tile': the whole cover, small."""
    cover = cover.convert("RGB")

    def centre(bw):
        return (W - bw) // 2

    def tile(why):
        return "tile", why, TILE, 0, 0

    rd = _read(cover)
    if rd["detail"] < FLAT_DETAIL:
        return (
            "glow",
            "flat: edges on %.1f %% of the cover" % (rd["detail"] * 100),
            BW,
            (BW - H) // 2,
            centre(BW),
        )
    if rd["plain"] and rd["mass"] < FLAT_MASS:
        return (
            "glow",
            "flat: %.1f %% of the cover is not ground" % (rd["mass"] * 100),
            BW,
            (BW - H) // 2,
            centre(BW),
        )
    lines = _letters(cover)
    busy = "busy: %d %% of the cover is calm" % round(rd["calm"] * 100)
    sc, rx, ry, rr, rings = _round(cover)
    if sc >= ROUND_MIN and 0.08 <= rr <= 0.50:
        if rings < 2:
            bw = int(clamp(120 / rr, 264, BW))
            top = int(round(ry * bw)) - H
            why = "a disc: centre on the rim"
        else:
            bw = int(clamp(190 / rr, 300, 466))
            top = int(round(ry * bw - RING_DROP * rr * bw)) - H
            why = "rings: centre below the rim"
        px0 = int(round(CX - rx * bw))
        if _cuts(lines, bw, top, px0) == 0:
            return "round", why, bw, top, px0
        return tile("lettering would be cut beside the round thing")
    if rd["calm"] < CALM or not SHARP_CALM:
        return tile(busy)
    if face:
        bw = int(round(min(BW, max(BW_MIN, FACE_PX / (face[3] - face[1])))))
        return (
            "face",
            "calm, face box",
            bw,
            int(round(face[3] * bw)) - CHIN_ROW,
            int(round(CX - (face[0] + face[2]) / 2 * bw)),
        )
    if rd["plain"]:
        y0, y1 = rd["ys"]
        x0, x1 = rd["xs"]
        kind, why = "figure", "a thing on a plain ground, fitted"
        bw0 = int(
            min(clamp(144 / max(0.05, y1 - y0), *BW_FIT), clamp(250 / max(0.05, x1 - x0), *BW_FIT))
        )

        def place(bw):
            top = min(int(round(y0 * bw)) - TOP_ROW, bw - H)
            return top, int(round(CX - (x0 + x1) / 2 * bw)), top - SHIFT, min(top + SHIFT, bw - H)
    else:
        bw0 = BW if rd["graphic"] else BW_PHOTO
        kind, why = (
            "field",
            (
                "a graphic all over"
                if rd["graphic"]
                else "a photograph, no face box: drawn smaller, read from above"
            ),
        )

        def place(bw):
            return _field_top(rd, bw, lines), centre(bw), (0 if rd["graphic"] else -48), bw - H

    for i, bw in enumerate(
        sorted({bw0, max(232, int(bw0 * 0.86)), max(232, int(bw0 * 0.74)), 232}, reverse=True)
    ):  # rule 6: move, then draw smaller
        top, px0, lo, hi = place(bw)
        px0 = max(W - bw - 110, min(110, px0))
        if _cuts(lines, bw, top, px0) == 0:
            return kind, why + (", drawn smaller for the lettering" if i else ""), bw, top, px0
        t = _settle(lines, bw, top, px0, lo, hi)
        if t is not None:
            return kind, why + ", moved for the lettering", bw, t, px0
    return tile("lettering would be cut")


# ---------------------------------------------------------------- drawing


def _band(cover, bw, top, px0):
    cov = cover.resize((bw, bw), Image.LANCZOS)
    px0 = max(W - bw - 110, min(110, px0))
    band = Image.new("RGB", (W, H))
    y0 = max(0, -top)
    y1 = min(H, bw - top)
    band.paste(cov.crop((0, top + y0, bw, top + y1)), (px0, y0))
    if y0 > 0:
        band.paste(band.crop((0, y0, W, y0 + 1)).resize((W, y0)), (0, 0))
    if y1 < H:
        band.paste(band.crop((0, y1 - 1, W, y1)).resize((W, H - y1)), (0, y1))
    if px0 > 0:
        band.paste(band.crop((px0, 0, px0 + 1, H)).resize((px0, H)), (0, 0))
    if px0 + bw < W:
        band.paste(
            band.crop((px0 + bw - 1, 0, px0 + bw, H)).resize((W - px0 - bw, H)), (px0 + bw, 0)
        )
    return band


_GEO = {}


def _geo(s):
    """Per pixel, once per scale: what depends only on the place."""
    if s not in _GEO:
        g = []
        for y in range(H // s):
            Y = (y + 0.5) * s - 0.5
            for x in range(W // s):
                d = dist((x + 0.5) * s - 0.5, Y)
                e = sstep(E_END, E_FULL, d) ** E_POW
                if e <= 0:
                    continue
                i = 0
                while i < len(FOCUS) - 1 and d > FOCUS[i + 1][0]:
                    i += 1
                f = (
                    0.0
                    if d <= FOCUS[0][0]
                    else 1.0
                    if i >= len(FOCUS) - 1
                    else sstep(FOCUS[i][0], FOCUS[i + 1][0], d)
                )
                if i >= len(FOCUS) - 1:
                    i = len(FOCUS) - 2
                g.append(
                    (
                        x,
                        y,
                        e,
                        i,
                        f,
                        sstep(FOCUS[0][0], FOCUS[-1][0], d),
                        sstep(40, 170, d),
                        TEXT_CAP * math.exp(max(0.0, Y - TEXT_Y) / 22.0),
                    )
                )
        _GEO[s] = g
    return _GEO[s]


def _exposure(band):
    px = band.load()
    ys = []
    for y in range(96, H, 3):
        for x in range(70, 396, 3):
            if dist(x, y) < 150:
                ys.append(lum([S2L[v] for v in px[x, y]]))
    ys.sort()
    p95 = ys[int(len(ys) * 0.95)]
    gain = min(GAIN_MAX, P95 / max(p95, 1e-4))
    mean = sum(ys) / len(ys) * gain
    return gain * MEAN_MAX / mean if mean > MEAN_MAX else gain


def _render(band, gain, lift, glow_only, s):
    """The picture at 1/s of its size. lift moves the exposure and the floor together. -> (image, felt brightness at full size)"""
    b = band if s == 1 else band.resize((W // s, H // s), Image.BOX)
    if glow_only:
        st = [b.filter(ImageFilter.GaussianBlur(FOCUS[-1][1] / s))] * 4
    else:
        st = [b if r == 0 else b.filter(ImageFilter.GaussianBlur(r / s)) for _, r in FOCUS]
    sp = [im.load() for im in st]
    gl = sp[-1]
    out = Image.new("RGB", (W // s, H // s))
    op = out.load()
    felt = 0.0
    g1 = gain * min(lift, 2.0) if lift > 1 else gain * lift
    floor = FLOOR * lift
    tanh = math.tanh
    L2S = (
        [int(round(l2s(i / 4095) * 255)) for i in range(4096)] if "L2S" not in _GEO else _GEO["L2S"]
    )
    _GEO["L2S"] = L2S
    for x, y, e, i, f, soft, t, cap in _geo(s):
        if glow_only:
            soft = 1.0
            a = gl[x, y]
            c = [S2L[a[0]], S2L[a[1]], S2L[a[2]]]
            g = c
        else:
            a = sp[i][x, y]
            if f <= 0:
                c = [S2L[a[0]], S2L[a[1]], S2L[a[2]]]
            else:
                bb = sp[i + 1][x, y]
                c = [
                    S2L[a[0]] * (1 - f) + S2L[bb[0]] * f,
                    S2L[a[1]] * (1 - f) + S2L[bb[1]] * f,
                    S2L[a[2]] * (1 - f) + S2L[bb[2]] * f,
                ]
            a = gl[x, y]
            g = [S2L[a[0]], S2L[a[1]], S2L[a[2]]]
        gm = max(g[0], g[1], g[2], 1e-4)
        g = [(v / gm) ** SAT_GLOW for v in g]
        c = [c[0] * g1, c[1] * g1, c[2] * g1]
        m = max(c[0], c[1], c[2], 1e-6)
        grey = 1 - sstep(0.06, 0.22, 1 - min(c) / m)
        if grey > 0:  # what has no colour: champagne at the rim to silver above
            pe = [PEARL_WARM[j] * (1 - t) + PEARL_COOL[j] * t for j in range(3)]
            Y0 = lum(c)
            c2 = [c[j] * pe[j] for j in range(3)]
            k = Y0 / max(lum(c2), 1e-6) * grey * 0.85
            c = [c[j] * (1 - grey * 0.85) + c2[j] * k for j in range(3)]
        if soft > 0:  # out of focus it turns from photograph to light
            m = max(c[0], c[1], c[2], 1e-5)
            p = 1 + (SAT_GLOW - 1) * soft
            c = [c[j] * (1 - soft) + (c[j] / m) ** p * m * soft for j in range(3)]
        fl = floor * (1 + 3.0 * soft)
        Y = lum(c)
        if Y < fl:
            gy = max(lum(g), 1e-4)
            k = (fl - Y) * (1 - Y / fl) / gy
            c = [c[0] + g[0] * k, c[1] + g[1] * k, c[2] + g[2] * k]
            Y = lum(c)
        if Y > 1e-6:
            k = P95_MAX * tanh(Y / P95_MAX) / Y * e
            c = [c[0] * k, c[1] * k, c[2] * k]
            Y *= k
        if Y > 1e-9 and cap < 1:
            k = cap * tanh(Y / cap) / Y
            c = [c[0] * k, c[1] * k, c[2] * k]
            Y *= k
        felt += Y + 0.25 * (max(c) - min(c))
        op[x, y] = (
            L2S[min(4095, int(c[0] * 4095 + 0.5))],
            L2S[min(4095, int(c[1] * 4095 + 0.5))],
            L2S[min(4095, int(c[2] * 4095 + 0.5))],
        )
    return out, felt * s * s


def _amount(band, gain, glow_only):
    """Rule 9: the lift at which the picture gives FELT, found on a quarter-size picture (three tries)."""
    l0 = 1.0
    f0 = _render(band, gain, l0, glow_only, 4)[1]
    if abs(f0 / FELT - 1) < 0.03:
        return l0
    l1 = clamp(l0 * (FELT / max(f0, 1.0)) ** 1.3, *LIFT)
    f1 = _render(band, gain, l1, glow_only, 4)[1]
    for _ in range(2):
        if abs(f1 / FELT - 1) < 0.03 or f1 == f0 or l1 == l0:
            break
        sl = math.log(f1 / f0) / math.log(l1 / l0)
        if sl <= 0.05:
            break
        l2 = clamp(l1 * (FELT / f1) ** (1 / sl), *LIFT)
        l0, f0 = l1, f1
        l1 = l2
        f1 = _render(band, gain, l1, glow_only, 4)[1]
    return l1


def _masses(cover, amount):
    """Rule 8: the cover's colour masses as light, each in its place. -> picture with felt brightness `amount`."""
    n = 48
    px = _data(cover.resize((n, n), Image.BOX))
    wt = []
    for c in px:
        mx = max(c)
        wt.append(0.04 + ((mx - min(c)) / mx) ** 1.5 * (mx / 255.0) if mx else 0.04)
    i0 = max(range(len(px)), key=lambda i: wt[i])
    cen = [px[i0]]  # seeds: the most vivid, then the farthest
    dmin = [(c[0] - cen[0][0]) ** 2 + (c[1] - cen[0][1]) ** 2 + (c[2] - cen[0][2]) ** 2 for c in px]
    while len(cen) < MASS_K:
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
    gw, gh = MASS_GRID
    cells = []
    sats = []
    for gy in range(gh):
        for gx in range(gw):
            vote = [0.0] * len(cen)
            for y in range(gy * n // gh, (gy + 1) * n // gh):
                for x in range(gx * n // gw, (gx + 1) * n // gw):
                    vote[lab[y * n + x]] += wt[y * n + x]
            c = cen[max(range(len(cen)), key=lambda i: vote[i])]
            lin = [S2L[int(clamp(v, 0, 255))] for v in c]
            mx = max(max(lin), 1e-4)
            sat = 1 - min(lin) / mx
            sats.append(sat)
            pure = [
                (v / mx) ** (1.0 + 0.5 * min(1.0, sat * 2.5)) for v in lin
            ]  # deeper when it has a colour; a neutral stays neutral
            lv = 0.10 + 0.90 * mx**0.5  # a dark mass gives less light, never none
            cells.append(
                tuple(int(round(l2s(v * lv * 0.5 / max(lum(pure), 0.25)) * 255)) for v in pure)
            )
    f = Image.new("RGB", (gw, gh))
    f.putdata(cells)
    f = f.resize((W // 2, H // 2), Image.BICUBIC).filter(ImageFilter.GaussianBlur(MASS_BLUR / 2.0))
    fp = f.load()
    out = Image.new("RGB", (W // 2, H // 2))
    op = out.load()
    total = 0.0
    buf = []
    bx, by, bw, bh = MASS_BOX
    tanh = math.tanh
    for x, y, e, i, fo, soft, t, cap in _geo(2):
        a = fp[
            int(clamp((x * 2 + 1 - bx) / float(bw), 0, 0.999) * (W // 2)),
            int(clamp((y * 2 + 1 - by) / float(bh), 0, 0.999) * (H // 2)),
        ]
        buf.append((x, y, S2L[a[0]] * e, S2L[a[1]] * e, S2L[a[2]] * e, cap))
        total += lum(buf[-1][2:5]) + 0.25 * (max(buf[-1][2:5]) - min(buf[-1][2:5]))
    k = amount / max(total * 4, 1.0)
    for x, y, r, g, b, cap in buf:
        c = [r * k, g * k, b * k]
        Y = lum(c)
        if Y > 1e-9:
            q = min(P95_MAX * tanh(Y / P95_MAX), cap * tanh(Y / cap) if cap < 1 else 1.0) / Y
            c = [c[0] * q, c[1] * q, c[2] * q]
        op[x, y] = (
            int(round(l2s(c[0]) * 255)),
            int(round(l2s(c[1]) * 255)),
            int(round(l2s(c[2]) * 255)),
        )
    out = out.resize((W, H), Image.BICUBIC)
    out = _trim(out, felt(out), amount)
    p = 1 - sstep(PEARL_LO, PEARL_HI, _colour(sats))
    if p <= 0:
        return out
    mix = Image.blend(out, _pearl(amount), p)
    return _trim(mix, felt(mix), amount)


def _colour(sats):
    """Rule 8: the mean saturation of the most coloured quarter of the fields."""
    quarter = len(sats) // 4
    return sum(sorted(sats)[-quarter:]) / quarter


def _pearl(amount):
    """Rule 8: the light of a cover without colour. It depends on nothing but `amount`."""
    buf = []
    total = 0.0
    tanh = math.tanh
    for x, y, e, _, _, _, t, cap in _geo(2):
        c = [(PEARL_WARM[j] * (1 - t) + PEARL_COOL[j] * t) * e for j in range(3)]
        buf.append((x, y, c, cap))
        total += lum(c) + 0.25 * (max(c) - min(c))
    k = amount / max(total * 4, 1.0)
    out = Image.new("RGB", (W // 2, H // 2))
    op = out.load()
    for x, y, c, cap in buf:
        c = [v * k for v in c]
        Y = lum(c)
        if Y > 1e-9:
            q = min(P95_MAX * tanh(Y / P95_MAX), cap * tanh(Y / cap) if cap < 1 else 1.0) / Y
            c = [v * q for v in c]
        op[x, y] = tuple(int(round(l2s(v) * 255)) for v in c)
    out = out.resize((W, H), Image.BICUBIC)
    return _trim(out, felt(out), amount)


def _tile(cover):
    """Rule 7: the whole cover, small. Square, without an edge."""
    t = cover.resize((TILE, TILE), Image.LANCZOS)
    ys = sorted(lum((S2L[r], S2L[g], S2L[b])) for r, g, b in _data(t))
    k = min(
        1.0, TILE_MEAN / max(sum(ys) / len(ys), 1e-3), TILE_P98 / max(ys[int(len(ys) * 0.98)], 1e-3)
    )
    if k < 0.99:
        t = t.point([int(round(l2s(S2L[i] * k) * 255)) for i in range(256)] * 3)
    return t


def make_light(cover, face=None):
    """cover: PIL image. face: (x0, y0, x1, y1), forehead to chin, as fractions of the cover, or None."""
    cover = cover.convert("RGB")
    if cover.size != (466, 466):
        cover = cover.resize(
            (466, 466), Image.LANCZOS
        )  # one size in, so every measure means the same
    kind, why, bw, top, px0 = choose(cover, face)
    tile = _tile(cover)
    if kind == "tile":
        light = _masses(cover, HALO_FELT)
        return Light(light, _masses(cover, FELT), tile, kind, why, (bw, top, px0), felt(light))
    band = _band(cover, bw, top, px0)
    gain = _exposure(band)
    half, _ = _render(band, gain, _amount(band, gain, True), True, 2)
    glow = half.resize((W, H), Image.BILINEAR)
    glow = _trim(glow, felt(glow))
    if kind == "glow":
        return Light(glow, glow, tile, kind, why, (bw, top, px0), FELT)
    light, f = _render(band, gain, _amount(band, gain, False), False, 1)
    return Light(_trim(light, f), glow, tile, kind, why, (bw, top, px0), FELT)


def _trim(im, f, to=None):
    """The last few per cent to FELT (or `to`), exactly: one table over the finished picture (linear light times FELT / f)."""
    k = clamp((to or FELT) / max(f, 1.0), 0.6, 1.25)
    return (
        im
        if abs(k - 1) < 0.005
        else im.point([int(round(l2s(S2L[i] * k) * 255)) for i in range(256)] * 3)
    )


def felt(im):
    """The felt brightness of a finished picture (the measure of rule 9)."""
    s = 0.0
    for r, g, b in _data(im):
        if r or g or b:
            c = (S2L[r], S2L[g], S2L[b])
            s += lum(c) + 0.25 * (max(c) - min(c))
    return s
