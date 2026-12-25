"""The rules of the light, on drawn covers. This file belongs to app/cover_light.py and changes with it."""

import pytest
import synthetic_covers

from app import cover_light
from app.cover_worker import luminances


@pytest.fixture(scope="module")
def lights():
    return {name: cover_light.make_light(draw()) for name, draw in synthetic_covers.ALL.items()}


def test_each_cover_gets_the_rule_and_the_band_of_the_design(lights):
    """Fixed results: a change here changes every picture, and needs a new RECIPE_VERSION."""
    assert {name: (light.kind, light.band) for name, light in lights.items()} == {
        "white": ("glow", (372, 70, 47)),
        "black": ("glow", (372, 70, 47)),
        "disc": ("round", (372, -46, 46)),
        "rings": ("round", (466, -71, 0)),
        "portrait": ("figure", (232, -37, 124)),
        "lettering": ("field", (372, 88, 47)),
        "busy": ("glow", (372, 70, 47)),
        "landscape": ("field", (300, -48, 83)),
    }


def test_size_black_corners_and_amount_of_light(lights):
    for name, light in lights.items():
        for image in (light.light, light.glow):
            assert (image.size, image.mode) == ((466, 232), "RGB")
            assert {image.getpixel(point) for point in ((0, 0), (465, 0), (233, 0))} == {(0, 0, 0)}
            assert abs(cover_light.felt(image) / cover_light.FELT - 1) <= cover_light.FELT_TOL, name


def test_no_glare_and_dark_behind_the_words(lights):
    for name, light in lights.items():
        assert max(luminances(light.light)) <= 0.50, name
        assert max(luminances(light.light.crop((0, 0, 466, 76)))) <= 0.03, name


def test_same_bytes_every_time_and_a_glow_is_both_pictures(lights):
    again = cover_light.make_light(synthetic_covers.disc())
    assert again.light.tobytes() == lights["disc"].light.tobytes()
    assert again.glow.tobytes() == lights["disc"].glow.tobytes()
    assert lights["white"].light is lights["white"].glow


def test_a_face_box_is_used():
    light = cover_light.make_light(synthetic_covers.portrait(), (0.33, 0.2, 0.67, 0.69))
    width, top, _ = light.band
    assert light.kind == "face"
    assert abs(0.69 * width - top - cover_light.CHIN_ROW) <= 1.5
