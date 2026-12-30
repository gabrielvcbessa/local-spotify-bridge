"""The rules of the light, on drawn covers. This file belongs to app/cover_light.py and changes with it."""

import pytest
import synthetic_covers
from PIL import Image, ImageDraw, ImageStat

from app import cover_light
from app.cover_worker import luminances

SIDE = 640


def lettering(size=6):
    image = Image.new("RGB", (SIDE, SIDE), (30, 30, 34))
    draw = ImageDraw.Draw(image)
    for y in range(180, 440, 4 * size):
        for x in range(120, 520, 2 * size):
            draw.rectangle((x, y, x + size - 1, y + 2 * size), fill=(240, 240, 240))
    return image


COVERS = {name: draw() for name, draw in synthetic_covers.ALL.items()} | {
    "all_black": Image.new("RGB", (SIDE, SIDE), (0, 0, 0)),
    "all_white": Image.new("RGB", (SIDE, SIDE), (255, 255, 255)),
    "red": Image.new("RGB", (SIDE, SIDE), (255, 0, 0)),
    "blue": Image.new("RGB", (SIDE, SIDE), (0, 0, 255)),
    "small_lettering": lettering(),
}


@pytest.fixture(scope="module")
def lights():
    return {name: cover_light.make_light(cover) for name, cover in COVERS.items()}


def edges(image, row, level=0.004):
    """From where to where a row is lit."""
    lit = [x for x, value in enumerate(luminances(image.crop((0, row, 466, row + 1)))) if value > level]
    return lit[0], lit[-1]


def test_every_cover_is_one_picture_and_says_so(lights):
    for name, light in lights.items():
        assert light.kind == "glow" and light.light is light.glow, name
        assert (light.light.size, light.light.mode) == ((466, 232), "RGB")
        assert {light.light.getpixel(point) for point in ((0, 0), (465, 0), (233, 0))} == {(0, 0, 0)}


@pytest.mark.parametrize("row", [150, 190, 231])
def test_the_light_is_equally_wide_for_every_cover(lights, row):
    """The owner saw it change its size from song to song, at the same loudness."""
    found = {name: edges(light.light, row) for name, light in lights.items()}
    widths = [right - left for left, right in found.values()]
    assert max(widths) - min(widths) <= 4, found


def test_every_cover_gives_about_the_same_light(lights):
    amounts = {name: sum(luminances(light.light)) for name, light in lights.items() if name != "blue"}
    assert max(amounts.values()) <= 1.45 * min(amounts.values()), amounts


def test_no_glare_and_dark_behind_the_words(lights):
    for name, light in lights.items():
        assert max(luminances(light.light)) <= 0.50, name
        assert max(luminances(light.light.crop((0, 0, 466, 76)))) <= 0.03, name


def test_the_same_part_of_every_cover_at_the_same_size():
    """A mark in the middle of the cover stands at one place, whatever is around it."""
    for ground, mark in (((20, 20, 20), (250, 250, 250)), ((240, 220, 40), (10, 10, 10)), ((120, 40, 160), (250, 240, 200))):
        cover = Image.new("RGB", (SIDE, SIDE), ground)
        ImageDraw.Draw(cover).rectangle((SIDE * 0.4, SIDE * 0.5, SIDE * 0.6, SIDE), fill=mark)
        row = luminances(cover_light.make_light(cover).light.crop((130, 225, 336, 226)))
        steps = [abs(b - a) for a, b in zip(row, row[1:])]
        left = max(range(103), key=steps.__getitem__) + 130
        right = max(range(103, 205), key=steps.__getitem__) + 130
        assert abs(right - left - 0.2 * cover_light.SIZE) <= 4 and abs(left + right - 466) <= 4, (ground, left, right)


def test_shapes_stay_and_small_lettering_goes():
    def contrast(cover):
        values = luminances(cover_light.make_light(cover).light.crop((180, 170, 286, 215)))
        return max(values) / max(min(values), 1e-4)

    shapes = Image.new("RGB", (SIDE, SIDE), (30, 30, 34))
    ImageDraw.Draw(shapes).rectangle((0, 0, SIDE // 2, SIDE), fill=(240, 240, 240))
    assert contrast(shapes) > 5
    assert contrast(lettering()) < 2


def test_the_colours_do_not_run_together_near_the_edge():
    """The owner saw a blurred ring round a clear middle: red and blue stripes must stay red and blue out there."""
    cover = Image.new("RGB", (SIDE, SIDE), (200, 40, 40))
    draw = ImageDraw.Draw(cover)
    for x in range(0, SIDE, 64):
        draw.rectangle((x, 0, x + 31, SIDE), fill=(40, 60, 200))
    light = cover_light.make_light(cover).light

    def apart(left):  # red against blue, over one stripe of each, 15 px wide
        raw = light.crop((left, 215, left + 30, 216)).tobytes()
        shares = [(r + 1) / (b + 1) for r, b in zip(raw[0::3], raw[2::3])]
        return max(shares) / min(shares)

    assert apart(218) > 12
    assert apart(83) > 12 and apart(353) > 12, (apart(83), apart(353))


def test_no_colour_that_the_cover_does_not_have(lights):
    """An enlarging filter that overshoots gave blue and green lines beside dark places."""
    cover = Image.new("RGB", (SIDE, SIDE), (250, 160, 60))
    ImageDraw.Draw(cover).rectangle((0, SIDE * 0.55, SIDE, SIDE), fill=(8, 6, 4))
    light = cover_light.make_light(cover).light
    assert all(r + 3 >= g and g + 6 >= b for r, g, b in light.getdata())


def test_without_colour_it_is_champagne_at_the_foot_and_silver_above(lights):
    for name in ("all_black", "all_white", "grey_collage"):
        light = lights[name].light
        foot, top = (ImageStat.Stat(light.crop(box)).mean for box in ((223, 222, 243, 232), (223, 100, 243, 110)))
        assert foot[0] > foot[2] and top[2] >= top[0], name


def test_every_cover_has_a_tile_that_is_the_whole_cover_and_not_too_bright(lights):
    side = cover_light.TILE
    for name, light in lights.items():
        assert (light.tile.size, light.tile.mode) == ((side, side), "RGB")
        values = sorted(luminances(light.tile))
        assert sum(values) / len(values) <= cover_light.TILE_MEAN + 0.005, name
        assert values[int(len(values) * 0.98)] <= cover_light.TILE_P98 + 0.01, name


def test_the_tile_size_is_part_of_the_version():
    assert cover_light.RECIPE_VERSION.endswith(f".{cover_light.TILE}")


def test_the_same_cover_gives_the_same_bytes_with_a_face_box_or_without(lights):
    again = cover_light.make_light(COVERS["disc"], (0.3, 0.2, 0.6, 0.6))
    assert again.light.tobytes() == lights["disc"].light.tobytes()
