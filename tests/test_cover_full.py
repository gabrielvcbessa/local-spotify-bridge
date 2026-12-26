"""The light over the whole glass. These rules belong to the drawing in app/cover_full.py."""

import synthetic_covers
import pytest
from PIL import Image, ImageDraw, ImageStat

from app import cover_full
from app.cover_worker import luminances


# Title, artist and status line on the glass of 466 x 466.
WORDS = ((47, 136, 419, 326), (118, 58, 348, 86))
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


def test_words_keep_a_contrast_of_seven_to_one(pictures):
    ink = luminances(ARTIST_INK)[0]
    for name, picture in pictures.items():
        assert (picture.size, picture.mode) == ((233, 233), "RGB")
        glass = picture.resize((466, 466), Image.Resampling.BILINEAR)
        brightest = max(max(luminances(glass.crop(box))) for box in WORDS)
        assert (ink + 0.05) / (brightest + 0.05) >= 7, name


def test_colours_stay_where_they_are_on_the_cover(pictures):
    left, right = (mean(pictures["red_blue"], box) for box in ((7, 107, 15, 127), (218, 107, 226, 127)))
    assert left[0] > 2 * left[2] and right[2] > 2 * right[0]
    top, foot = (mean(pictures["sky_ground"], box) for box in ((107, 6, 127, 13), (107, 218, 127, 226)))
    assert top[2] > 1.4 * top[0] and foot[0] > 1.4 * foot[2]


def test_a_cover_without_colour_is_pearl(pictures):
    for name in ("white", "grey_collage"):
        top, foot = (mean(pictures[name], box) for box in ((107, 6, 127, 13), (107, 218, 127, 226)))
        assert foot[0] > foot[2] and top[2] > top[0], name


def test_the_same_cover_gives_the_same_bytes():
    cover = synthetic_covers.collage()
    assert cover_full.make_small(cover).tobytes() == cover_full.make_small(cover).tobytes()
