"""The light over the whole glass. These rules belong to the drawing in app/cover_full.py."""

import synthetic_covers
import pytest
from PIL import Image, ImageDraw, ImageStat

from app import cover_full
from app.cover_worker import luminances


# The glass of 466 x 466: title and artist as they usually stand, and the largest block they can fill.
USUAL = (60, 170, 406, 292)
LARGEST = (47, 136, 419, 326)
ARTIST_INK = Image.new("RGB", (1, 1), (232, 230, 220))


def halves(first, second, *, across=False):
    image = Image.new("RGB", (640, 640), first)
    ImageDraw.Draw(image).rectangle((0, 320, 640, 640) if across else (320, 0, 640, 640), fill=second)
    return image


HARD = {
    "yellow_white": halves((255, 255, 0), (255, 255, 255)),
    "red_blue": halves((230, 20, 30), (20, 60, 230)),
    "sky_ground": halves((40, 120, 240), (240, 140, 20), across=True),
    "green": halves((0, 255, 0), (0, 255, 0)),
}


@pytest.fixture(scope="module")
def pictures():
    covers = {name: draw() for name, draw in synthetic_covers.ALL.items()} | HARD
    return {name: cover_full.make_small(cover) for name, cover in covers.items()}


def mean(picture, box):
    return ImageStat.Stat(picture.crop(box)).mean


def test_words_stay_readable(pictures):
    ink = luminances(ARTIST_INK)[0]
    for name, picture in pictures.items():
        assert (picture.size, picture.mode) == ((233, 233), "RGB")
        glass = picture.resize((466, 466), Image.Resampling.BILINEAR)
        for box, least in ((USUAL, 5), (LARGEST, 4)):
            brightest = max(luminances(glass.crop(box)))
            assert (ink + 0.05) / (brightest + 0.05) >= least, (name, box)


def test_there_is_no_ring_at_the_edge():
    """The light only grows toward the edge, slowly: no step between neighbours of a plain cover."""
    picture = cover_full.make_small(Image.new("RGB", (640, 640), (200, 40, 40)))
    row = [picture.getpixel((x, 116))[0] for x in range(116, 232)]
    assert all(0 <= b - a <= 4 for a, b in zip(row, row[1:], strict=False)), row


def test_colours_stay_where_they_are_on_the_cover(pictures):
    left, right = (mean(pictures["red_blue"], box) for box in ((7, 107, 15, 127), (218, 107, 226, 127)))
    assert left[0] > 2 * left[2] and right[2] > 2 * right[0]
    top, foot = (mean(pictures["sky_ground"], box) for box in ((107, 6, 127, 13), (107, 218, 127, 226)))
    assert top[2] > 1.4 * top[0] and foot[0] > 1.4 * foot[2]


def test_shapes_stay_and_lettering_goes():
    """The title stands on this picture: nothing on the cover may read like a word beside it."""

    def contrast(width):
        cover = Image.new("RGB", (640, 640), (60, 60, 60))
        draw = ImageDraw.Draw(cover)
        for x in range(0, 640, 2 * width):
            draw.rectangle((x, 0, x + width - 1, 640), fill=(230, 230, 230))
        values = luminances(cover_full.make_small(cover).crop((60, 180, 173, 182)))
        return max(values) / min(values)

    assert contrast(80) > 2
    assert contrast(8) < 1.25


def test_a_dark_cover_is_seen_as_well_as_a_white_one(pictures):
    amounts = [sum(luminances(pictures[name])) for name in ("black", "white", "yellow_white")]
    assert max(amounts) <= 2.6 * min(amounts), amounts


def test_the_same_cover_gives_the_same_bytes():
    cover = synthetic_covers.collage()
    assert cover_full.make_small(cover).tobytes() == cover_full.make_small(cover).tobytes()
