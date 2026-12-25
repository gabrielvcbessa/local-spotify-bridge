"""The rules of the light, on drawn covers."""

import io

import pytest
import synthetic_covers
from PIL import Image, ImageChops

from app import cover_light
from app.cover_worker import MAX_BYTES, BadBundle, held_down, make_bundle, read_bundle


@pytest.fixture(scope="module")
def lights():
    return {name: cover_light.make_light(draw()) for name, draw in synthetic_covers.ALL.items()}


@pytest.fixture(scope="module")
def bundles():
    return {name: make_bundle(png(draw())) for name, draw in synthetic_covers.ALL.items()}


def png(image):
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def luminances(image):
    table = cover_light.S2L
    data = image.tobytes()
    return [
        cover_light.lum((table[data[i]], table[data[i + 1]], table[data[i + 2]]))
        for i in range(0, len(data), 3)
    ]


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


def test_a_song_stays_under_the_size_limit(bundles):
    for name, data in bundles.items():
        header, files = read_bundle(data)
        assert {key: len(value) for key, value in files.items() if len(value) > MAX_BYTES[key]} == {}, name
        assert sum(map(len, files.values())) < 200_000
        for entry in header["pictures"]:
            with Image.open(io.BytesIO(files[entry["name"]])) as image:
                assert (image.format, image.size) == ("JPEG", (entry["width"], entry["height"]))
                assert "progression" not in image.info


def test_encoding_adds_no_bands_and_no_stray_light(bundles, lights):
    """One step of RGB565 is 4 to 8 levels. Averages of 8 x 8 pixels stay within 2, so no band can appear."""
    for name, data in bundles.items():
        _, files = read_bundle(data)
        original = cover_light.make_light(synthetic_covers.ALL[name]().resize((466, 466), Image.LANCZOS))
        for key in ("light", "glow"):
            wanted, decoded = getattr(original, key), Image.open(io.BytesIO(files[key]))
            small = [image.resize((58, 29), Image.Resampling.BOX) for image in (wanted, decoded)]
            assert max(high for _, high in ImageChops.difference(*small).getextrema()) <= 2, name
            red, green, blue = wanted.split()
            brightest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
            black = brightest.point(lambda value: 255 if value == 0 else 0)
            stray = Image.composite(decoded, Image.new("RGB", decoded.size), black)
            assert max(high for _, high in stray.getextrema()) <= 4, name


def test_held_down_cover_keeps_dark_covers_and_tames_bright_ones():
    def bright(image):
        values = sorted(luminances(image))
        return values[int(len(values) * 0.97)]

    black = synthetic_covers.black()
    assert held_down(black) is black
    assert bright(held_down(synthetic_covers.white())) == pytest.approx(0.24, abs=0.005)
    assert bright(held_down(synthetic_covers.disc())) == pytest.approx(0.24, abs=0.005)


def test_a_wide_cover_is_cropped_not_squeezed():
    square = synthetic_covers.disc()
    wide = Image.new("RGB", (900, 640), square.getpixel((0, 0)))
    wide.paste(square, (130, 0))
    assert make_bundle(png(wide)) == make_bundle(png(square))


@pytest.mark.parametrize("damage", ["short", "long", "flipped", "recipe", "empty", "text"])
def test_a_damaged_bundle_is_refused(bundles, damage):
    data = bundles["black"]
    broken = {
        "short": data[:-1],
        "long": data + b"x",
        "flipped": data[:-1] + bytes([data[-1] ^ 1]),
        "recipe": data.replace(b'"recipe":"', b'"recipe":"0', 1),
        "empty": b"",
        "text": b"[1]\n",
    }[damage]
    with pytest.raises(BadBundle):
        read_bundle(broken)
