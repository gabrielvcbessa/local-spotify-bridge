"""The cover over the whole glass, out of focus: an option beside the light at the bottom (cover_light.py).

`make_small(cover)` returns a soft picture of 233 x 233, half the size of the round glass. Nothing in it is finer
than the blur, so the device enlarges it to 466 x 466 bilinearly. The colour runs to the edge of the glass: there
is no ring, line or border anywhere.

This file can be replaced as a whole. The rest of the bridge uses only RECIPE_VERSION, SMALL, make_small(cover) and warm_up().
Any change to the picture needs a new RECIPE_VERSION.

BLUR    A share of the cover's width, the same for every cover. At 2 % people and shapes are known again while
        lettering is gone, so nothing on the cover competes with the title that stands on it.
DEEP    In the middle it is dark but not grey, and a place without colour is darker still, for the words.
FOOT    The light comes from below: a pool about the lowest point of the glass, fading upward.
SIDE    Toward the edge it gains slowly, over 130 px, less above than below.
REST    How bright a place is: these three, times what the cover has there. The brightest places of any cover
        count as 1, so a dark cover is seen as well as a white one.
HUE     Black has no colour. It borrows a little of the colour round about, so that it is not dead.
"""

import math

from PIL import Image

from .cover_blur import L2S, colour_about, blur, lum, numbers, planes, sstep

RECIPE_VERSION = "12"
SMALL = 233

C = 233.0  # The centre of the glass, which is 466 wide.
BLUR = 0.02  # Of the width of the cover.
DEEP_LO, DEEP_HI = 0.016, 0.064  # Luminance (linear) at the centre, and at radius 200.
DEEP_GREY = 0.45  # A colourless place has only this share of it: grey at 4 % looks like a grey screen.
FOOT_Y, FOOT_REACH = 0.34, 205  # The light from below: luminance, and how far it reaches in px.
SIDE_Y = 0.10  # What it gains at the edge.
TOP_SHARE = 0.55  # The edge above the centre has this share of the edge below.
BRIGHT = 0.85  # This share of the places is darker than what counts as 1.
DARKEST = 0.12  # A black place keeps this share of the light.
SAT = 1.25
HUE_SHARE, HUE_LEAST = 0.05, 0.001

_T = []


def _target():
    """What is asked of each place, once: (index, luminance in the deep, luminance of foot and side) inside the glass."""
    if not _T:
        for y in range(SMALL):
            for x in range(SMALL):
                dx, dy = x * 2 + 1 - C, y * 2 + 1 - C
                r = math.hypot(dx, dy)
                if r > C + 5:
                    continue  # behind the edge of the glass
                deep = DEEP_LO + (DEEP_HI - DEEP_LO) * sstep(40, 200, r)
                foot = FOOT_Y * (1 - sstep(0, 1, math.hypot(dx * 0.62, 250 - dy) / FOOT_REACH)) ** 1.35
                below = TOP_SHARE + (1 - TOP_SHARE) * sstep(-140, 140, dy)
                side = SIDE_Y * sstep(120, 250, r) ** 1.4 * below
                _T.append((y * SMALL + x, deep, foot + side))
    return _T


def warm_up():
    """What the first picture would have to compute for all that follow."""
    _target()


def make_small(cover):
    """cover: PIL image, any size -> PIL image 233 x 233 RGB: the soft picture that travels."""
    cover = cover.convert("RGB").resize((SMALL, SMALL), Image.Resampling.BOX)
    light = planes(cover)
    hue = [numbers(p.resize((SMALL, SMALL), Image.Resampling.BILINEAR)) for p in colour_about(light, SMALL * 0.0966, 58)]
    red, green, blue = (numbers(blur(p, SMALL * BLUR)) for p in light)
    target = _target()
    mean = sum(lum(red[i], green[i], blue[i]) for i, _, _ in target) / len(target)
    own = HUE_SHARE * mean + HUE_LEAST
    places = []
    for i, deep, bright in target:
        r = max(1e-9, red[i] + hue[0][i] * own)
        g = max(1e-9, green[i] + hue[1][i] * own)
        b = max(1e-9, blue[i] + hue[2][i] * own)
        m = max(r, g, b, 1e-6)
        r, g, b = (r / m) ** SAT * m, (g / m) ** SAT * m, (b / m) ** SAT * m
        places.append((i, r, g, b, lum(r, g, b) + 1e-6, 1 - min(r, g, b) / m, deep, bright))
    full = max(sorted(p[4] for p in places)[int(len(places) * BRIGHT)], 0.01)
    tanh, one = math.tanh, math.tanh(1.0)
    out = bytearray(SMALL * SMALL * 3)
    for i, r, g, b, y, sat, deep, bright in places:
        want = (deep * (DEEP_GREY + (1 - DEEP_GREY) * min(1.0, sat * 1.6)) + bright) * (
            DARKEST + (1 - DARKEST) * tanh(y / full) / one
        )
        k = min(want / y, 1.0 / max(r, g, b)) * 4095  # never beyond full
        out[i * 3] = L2S[int(r * k + 0.5)]
        out[i * 3 + 1] = L2S[int(g * k + 0.5)]
        out[i * 3 + 2] = L2S[int(b * k + 0.5)]
    return Image.frombytes("RGB", (SMALL, SMALL), bytes(out))
