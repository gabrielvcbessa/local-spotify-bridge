"""Covers drawn for the tests. The repository holds no real ones."""

import random

from PIL import Image, ImageDraw, ImageFilter


SIZE = 640


def _new(color):
    image = Image.new("RGB", (SIZE, SIZE), color)
    return image, ImageDraw.Draw(image)


def white():
    return _new((250, 250, 248))[0]


def black():
    return _new((6, 6, 8))[0]


def disc():
    image, draw = _new((30, 90, 60))
    draw.ellipse((170, 170, 470, 470), fill=(240, 180, 40))
    return image


def rings():
    image, draw = _new((20, 30, 80))
    for step, radius in enumerate(range(300, 20, -40)):
        color = (230, 120, 60) if step % 2 else (30, 40, 110)
        draw.ellipse((320 - radius, 320 - radius, 320 + radius, 320 + radius), fill=color)
    return image


def portrait():
    """A head and shoulders on a plain ground."""
    image, draw = _new((190, 60, 40))
    draw.ellipse((120, 430, 520, 900), fill=(40, 50, 90))
    draw.ellipse((210, 130, 430, 440), fill=(225, 180, 150))
    draw.chord((200, 110, 440, 330), 180, 360, fill=(40, 25, 20))
    for x in (275, 365):
        draw.ellipse((x - 14, 270, x + 14, 290), fill=(30, 20, 20))
    draw.line((285, 370, 355, 370), fill=(130, 40, 40), width=10)
    return image


def lettering():
    """A cover full of tall letters: no band can show them whole."""
    image, draw = _new((235, 225, 60))
    for top in (20, 340):
        for x in range(30, 600, 44):
            draw.rectangle((x, top, x + 20, top + 270), fill=(10, 10, 10))
    return image


def busy():
    """Noise in every colour: the largest JPEG a cover can give."""
    source = random.Random(3)
    small = Image.new("RGB", (320, 320))
    small.putdata([tuple(source.randrange(256) for _ in range(3)) for _ in range(320 * 320)])
    return small.resize((SIZE, SIZE), Image.Resampling.BICUBIC)


def landscape():
    """Soft and wide, close to a photograph."""
    source = random.Random(5)
    image, draw = _new((120, 160, 210))
    for _ in range(260):
        x, y, r = source.randrange(SIZE), source.randrange(SIZE), source.randrange(8, 90)
        shade = 60 + y // 5
        draw.ellipse((x - r, y - r, x + r, y + r), fill=(shade, source.randrange(60, 170), 230 - y // 4))
    return image.filter(ImageFilter.GaussianBlur(2))


def collage():
    """What most covers are: people, lettering and pictures over everything."""
    image = landscape()
    draw = ImageDraw.Draw(image)
    source = random.Random(7)
    for x in (90, 260, 430):
        draw.ellipse((x - 20, 300, x + 170, 640), fill=tuple(source.randrange(30, 220) for _ in range(3)))
        draw.ellipse((x, 150, x + 130, 320), fill=(source.randrange(120, 230), 140, 110))
        draw.line((x + 40, 270, x + 95, 270), fill=(90, 20, 20), width=8)
    for x in range(40, 600, 36):
        draw.rectangle((x, 480, x + 16, 590), fill=(250, 220, 40))
        top = 480 + source.randrange(90)
        draw.rectangle((x, top, x + 34, top + 18), fill=(250, 220, 40))
    return image


def grey_collage():
    """A black and white photograph."""
    return collage().convert("L").convert("RGB")


ALL = {
    draw.__name__: draw for draw in (white, black, disc, rings, portrait, lettering, busy, landscape, collage, grey_collage)
}
