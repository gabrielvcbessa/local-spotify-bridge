"""Draws a contact sheet of what the bridge makes of the covers in a folder.

    python scripts/cover_sheet.py path/to/covers sheet.png

Each row shows the cover, the held-down cover, the light, the glow, the tile and the light for the whole glass, exactly as the knob decodes them,
with the rule that was used and the sizes. Nothing leaves this computer. Do not commit real covers.
"""

import argparse
import sys
import time
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import cover_light  # noqa: E402
from app.cover_worker import make_bundle, read_bundle  # noqa: E402

SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
SIDE, GAP, TEXT = 233, 12, 34
WIDTHS = {"cover": SIDE, "held": SIDE, "light": 466, "glow": 466, "tile": cover_light.TILE, "full": SIDE}


def draw_row(path: Path) -> tuple[Image.Image, str]:
    started = time.perf_counter()
    header, files = read_bundle(make_bundle(path.read_bytes()))
    seconds = time.perf_counter() - started
    total = sum(len(data) for data in files.values())
    row = Image.new("RGB", (sum(WIDTHS.values()) + GAP * (len(WIDTHS) + 1), SIDE + TEXT + GAP), (24, 24, 24))
    x = GAP
    for name, width in WIDTHS.items():
        image = Image.open(BytesIO(files[name]))
        row.paste(image.resize((width, width * image.height // image.width)), (x, GAP))
        x += width + GAP
    sizes = ", ".join(f"{name} {len(data) / 1000:.0f} kB" for name, data in files.items())
    text = f"{path.name}: {header['kind']} ({header['reason']}), {sizes}, {total / 1000:.0f} kB, {seconds:.1f} s"
    ImageDraw.Draw(row).text((GAP, SIDE + GAP + 8), text, fill=(230, 230, 230))
    return row, text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    options = parser.parse_args()
    rows = []
    for path in sorted(options.folder.iterdir()):
        if path.suffix.lower() not in SUFFIXES:
            continue
        try:
            row, text = draw_row(path)
        except (OSError, ValueError) as exc:
            print(f"{path.name}: skipped, {exc}", file=sys.stderr)
            continue
        print(text)
        rows.append(row)
    if not rows:
        print("There are no covers in this folder.", file=sys.stderr)
        return 1
    sheet = Image.new("RGB", (rows[0].width, sum(row.height for row in rows)))
    y = 0
    for row in rows:
        sheet.paste(row, (0, y))
        y += row.height
    sheet.save(options.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
