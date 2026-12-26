"""The rules of the light, on drawn covers. This file belongs to app/cover_light.py and changes with it."""

import pytest
import synthetic_covers
from PIL import Image, ImageChops, ImageStat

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
        "lettering": ("tile", (cover_light.TILE, 0, 0)),
        "busy": ("glow", (372, 70, 47)),
        "landscape": ("tile", (cover_light.TILE, 0, 0)),
        "collage": ("tile", (cover_light.TILE, 0, 0)),
        "grey_collage": ("tile", (cover_light.TILE, 0, 0)),
    }


def test_size_black_corners_and_amount_of_light(lights):
    for name, light in lights.items():
        for image in (light.light, light.glow):
            assert (image.size, image.mode) == ((466, 232), "RGB")
            assert {image.getpixel(point) for point in ((0, 0), (465, 0), (233, 0))} == {(0, 0, 0)}
            halo = light.kind == "tile" and image is light.light
            wanted = cover_light.HALO_FELT if halo else cover_light.FELT
            assert abs(cover_light.felt(image) / wanted - 1) <= cover_light.FELT_TOL, name


def test_no_glare_and_dark_behind_the_words(lights):
    for name, light in lights.items():
        assert max(luminances(light.light)) <= 0.50, name
        assert max(luminances(light.light.crop((0, 0, 466, 76)))) <= 0.03, name


def test_every_cover_has_a_tile_that_is_the_whole_cover_and_not_too_bright(lights):
    side = cover_light.TILE
    for name, light in lights.items():
        assert (light.tile.size, light.tile.mode) == ((side, side), "RGB")
        values = sorted(luminances(light.tile))
        assert sum(values) / len(values) <= cover_light.TILE_MEAN + 0.005, name
        assert values[int(len(values) * 0.98)] <= cover_light.TILE_P98 + 0.01, name
        # The same picture up to one factor, into the corners.
        cover = synthetic_covers.ALL[name]().resize((466, 466), Image.Resampling.LANCZOS)
        cover = luminances(cover.resize((side, side), Image.Resampling.LANCZOS))
        factor = sum(luminances(light.tile)) / sum(cover)
        assert factor <= 1.001, name
        assert max(abs(a * factor - b) for a, b in zip(cover, luminances(light.tile), strict=True)) < 0.02, name


def test_the_light_of_a_tile_has_no_picture_in_it(lights):
    """The device draws the tile. Without it the light is as smooth as the glow."""
    light = lights["collage"]
    pixels = light.light.convert("L").load()
    assert max(abs(pixels[x, y] - pixels[x + 1, y]) for x in range(60, 400) for y in range(100, 232)) <= 3


@pytest.mark.parametrize("side", [112, 160])
def test_another_tile_size_needs_one_constant(monkeypatch, side):
    monkeypatch.setattr(cover_light, "TILE", side)
    assert cover_light.make_light(synthetic_covers.collage()).tile.size == (side, side)


def test_the_tile_size_is_part_of_the_version():
    assert cover_light.RECIPE_VERSION.endswith(f".{cover_light.TILE}")


def test_a_face_box_does_not_make_a_busy_cover_a_band():
    assert cover_light.make_light(synthetic_covers.collage(), (0.3, 0.2, 0.6, 0.6)).kind == "tile"


def test_a_busy_cover_without_colour_gives_a_pearl_light(lights):
    grey = lights["grey_collage"]
    sepia = Image.merge(
        "RGB", [synthetic_covers.grey_collage().getchannel(0).point(lambda v, k=k: int(v * k)) for k in (1, 0.9, 0.8)]
    )
    pearl = cover_light._pearl(cover_light.FELT)
    assert grey.glow.tobytes() == pearl.tobytes() == cover_light.make_light(sepia).glow.tobytes()
    assert grey.light.tobytes() == cover_light._pearl(cover_light.HALO_FELT).tobytes()
    assert lights["collage"].glow.tobytes() != pearl.tobytes()
    pixels = pearl.load()
    assert max(abs(a - b) for y in range(232) for x in range(465) for a, b in zip(pixels[x, y], pixels[x + 1, y])) <= 3
    warm, cool = pixels[233, 231], pixels[233, 100]
    assert warm[0] > warm[2] and cool[2] > cool[0]


def test_from_grey_to_colour_the_light_never_jumps():
    grey, colour = (draw().resize((466, 466)) for draw in (synthetic_covers.grey_collage, synthetic_covers.collage))
    glows = [
        cover_light._masses(Image.blend(grey, colour, step / 20), cover_light.FELT).resize((58, 29))
        for step in range(21)
    ]
    for old, new in zip(glows, glows[1:]):
        assert max(ImageStat.Stat(ImageChops.difference(old, new)).mean) <= 12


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
