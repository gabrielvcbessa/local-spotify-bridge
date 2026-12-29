"""What the two drawings of a cover share: light in linear numbers, and a blur that keeps it exact.

Pillow blurs 8 bit pictures only, and 8 bits of linear light are too few for the dark. Its `resize` also takes
pictures of floats, so the blur is made of that: twice a little smaller and back again.
"""

from array import array

from PIL import Image


def s2l(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def l2s(c):
    c = min(1.0, max(0.0, c))
    return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


S2L = [s2l(i / 255) for i in range(256)]
L2S = [int(round(l2s(i / 4095) * 255)) for i in range(4096)]


def lum(r, g, b):
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def sstep(a, b, x):
    t = min(1.0, max(0.0, (x - a) / (b - a)))
    return t * t * (3 - 2 * t)


def plane(values, size):
    """A picture of floats from an iterable of numbers."""
    return Image.frombytes("F", size, array("f", values).tobytes())


def numbers(image):
    out = array("f")
    out.frombytes(image.tobytes())
    return out


def planes(image):
    """The red, green and blue light of an RGB picture, linear."""
    raw = image.tobytes()
    return [plane(map(S2L.__getitem__, raw[c::3]), image.size) for c in range(3)]


def blur(image, sigma):
    """Very nearly a Gaussian of `sigma` pixels, for a square picture of floats."""
    w = image.width
    for step in (1.12, 1.28):  # two sizes, so that the grid of the one does not show in the other
        n = max(6, round(w / (step * sigma)))
        if n < w:
            image = image.resize((n, n), Image.Resampling.BILINEAR).resize((w, w), Image.Resampling.BILINEAR)
    return image


def colour_about(rgb, sigma, size):
    """The colour round about each place at luminance 1, on a grid of `size`: the coloured places count most.

    A black place has no colour of its own; it borrows this one.
    """
    small = [numbers(p.resize((size, size), Image.Resampling.BOX)) for p in rgb]
    weight = []
    for r, g, b in zip(*small):
        weight.append(0.004 + max(r, g, b) - min(r, g, b))
    s = sigma * size / rgb[0].width
    total = numbers(blur(plane(weight, (size, size)), s))
    sums = [numbers(blur(plane((v * w for v, w in zip(p, weight)), (size, size)), s)) for p in small]
    out = [array("f"), array("f"), array("f")]
    for r, g, b, w in zip(*sums, total):
        r, g, b = max(0.0, r) + 1e-6, max(0.0, g) + 1e-6, max(0.0, b) + 1e-6  # all black: a plain grey
        y = lum(r, g, b)
        out[0].append(r / y)
        out[1].append(g / y)
        out[2].append(b / y)
    return [plane(p, (size, size)) for p in out]
