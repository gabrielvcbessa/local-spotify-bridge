"""Encoding and packing of the pictures. Nothing here knows the rules of the drawing."""

import io
import subprocess
import sys
from types import SimpleNamespace

import pytest
import synthetic_covers
from PIL import Image, ImageChops, ImageStat

from app import cover_full, cover_light, cover_worker
from app.cover_worker import MAX_BYTES, BadBundle, held_down, luminances, make_bundle, read_bundle


@pytest.fixture(scope="module")
def lights():
    return {
        name: cover_light.make_light(draw().resize((466, 466), Image.Resampling.LANCZOS))
        for name, draw in synthetic_covers.ALL.items()
    }


@pytest.fixture(scope="module")
def bundles():
    return {name: make_bundle(png(draw())) for name, draw in synthetic_covers.ALL.items()}


def png(image):
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def drawing(size=(466, 232), mode="RGB", tile=None, kind="figure"):
    """The smallest thing that can stand in for the generator."""
    picture = Image.new(mode, size)
    square = Image.new("RGB", (tile or cover_light.TILE,) * 2)
    return lambda cover, face=None: SimpleNamespace(
        light=picture, glow=picture, tile=square, kind=kind, reason=str(face)
    )


def test_another_drawing_needs_only_the_agreed_result(monkeypatch):
    monkeypatch.setattr(cover_light, "make_light", drawing())
    header, files = read_bundle(make_bundle(png(synthetic_covers.black()), (0.1, 0.2, 0.3, 0.4)))
    assert (header["kind"], header["reason"], header["face"]) == ("band", "(0.1, 0.2, 0.3, 0.4)", True)
    assert set(files) == {"cover", "held", "light", "glow", "tile", "full"}


@pytest.mark.parametrize("wrong", [{"size": (466, 466)}, {"mode": "L"}, {"tile": 100}])
def test_a_drawing_of_the_wrong_shape_is_refused(monkeypatch, wrong):
    monkeypatch.setattr(cover_light, "make_light", drawing(**wrong))
    with pytest.raises(ValueError, match="The drawing gave"):
        make_bundle(png(synthetic_covers.black()))


def test_the_recipe_version_comes_from_the_drawings():
    assert cover_worker.RECIPE_VERSION.startswith(f"{cover_light.RECIPE_VERSION}-{cover_full.RECIPE_VERSION}-")


def test_the_worker_imports_only_what_it_needs():
    """Each import costs time at every start of the process."""
    code = "import sys, app.cover_worker; print(*(name for name in sys.modules if name.split('.')[0] in ('app', 'pydantic', 'httpx', 'asyncio')))"
    found = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert sorted(found) == ["app", "app.cover_blur", "app.cover_full", "app.cover_light", "app.cover_worker", "app.crop"]


def test_a_song_stays_under_the_size_limit(bundles):
    for name, data in bundles.items():
        header, files = read_bundle(data)
        assert {key: len(value) for key, value in files.items() if len(value) > MAX_BYTES[key]} == {}, name
        assert sum(map(len, files.values())) < 215_000
        for entry in header["pictures"]:
            with Image.open(io.BytesIO(files[entry["name"]])) as image:
                assert (image.format, image.size) == ("JPEG", (entry["width"], entry["height"]))
                assert "progression" not in image.info


@pytest.mark.parametrize(
    "drawn, sent", [("tile", "tile"), ("glow", "glow"), ("round", "band"), ("field", "band"), ("face", "band")]
)
def test_the_device_gets_three_kinds_and_always_a_tile(monkeypatch, drawn, sent):
    monkeypatch.setattr(cover_light, "make_light", drawing(kind=drawn))
    header, files = read_bundle(make_bundle(png(synthetic_covers.white())))
    assert header["kind"] == sent
    assert Image.open(io.BytesIO(files["tile"])).size == (120, 120)


def test_the_tile_keeps_its_brightness_limits_and_its_detail(bundles, lights):
    for name in ("white", "portrait", "landscape", "collage"):
        _, files = read_bundle(bundles[name])
        decoded = Image.open(io.BytesIO(files["tile"]))
        values = sorted(luminances(decoded))
        assert sum(values) / len(values) <= cover_light.TILE_MEAN + 0.01
        assert values[int(len(values) * 0.98)] <= cover_light.TILE_P98 + 0.02
        difference = ImageChops.difference(decoded, lights[name].tile)
        assert max(ImageStat.Stat(difference).mean) < 3, name


def test_encoding_adds_no_bands_and_no_stray_light(bundles, lights):
    """One step of RGB565 is 4 to 8 levels. Averages of 8 x 8 pixels stay within 2 (`full`: 3), so no band can appear."""
    for name, data in bundles.items():
        _, files = read_bundle(data)
        drawn = cover_full.make_small(synthetic_covers.ALL[name]())
        small = [
            image.resize((29, 29), Image.Resampling.BOX, box=(0, 0, 232, 232))
            for image in (drawn, Image.open(io.BytesIO(files["full"])))
        ]
        assert max(high for _, high in ImageChops.difference(*small).getextrema()) <= 3, name
        for key in ("light", "glow"):
            wanted, decoded = getattr(lights[name], key), Image.open(io.BytesIO(files[key]))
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
