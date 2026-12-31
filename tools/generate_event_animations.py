"""Build lightweight looping GIFs from the project's original event artwork."""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from bot.photos import ANIMATIONS_DIR, EVENT_ANIMATIONS, EVENT_PHOTOS, PHOTOS_DIR

FRAME_COUNT = 20
FRAME_DURATION_MS = 100
MAX_WIDTH = 720


def _frame(source: Image.Image, index: int) -> Image.Image:
    phase = 2 * math.pi * index / FRAME_COUNT
    zoom = 1 + 0.012 * (1 - math.cos(phase)) / 2
    width = round(source.width * zoom)
    height = round(source.height * zoom)
    zoomed = source.resize((width, height), Image.Resampling.LANCZOS)
    left = (width - source.width) // 2
    top = (height - source.height) // 2
    zoomed = zoomed.crop((left, top, left + source.width, top + source.height))

    center_x = round((0.5 - 0.5 * math.cos(phase)) * source.width)
    glow = Image.new("L", source.size, 0)
    draw = ImageDraw.Draw(glow)
    offset = round(source.height * 0.3)
    draw.line(
        (center_x - offset, 0, center_x + offset, source.height),
        fill=32,
        width=max(16, source.width // 30),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(radius=source.width // 35))
    red_light = Image.new("RGB", source.size, (255, 94, 72))
    return Image.composite(red_light, zoomed, glow)


def _write_animation(source_path: Path, destination: Path) -> None:
    with Image.open(source_path) as image:
        image.thumbnail((MAX_WIDTH, MAX_WIDTH), Image.Resampling.LANCZOS)
        base = image.convert("RGB")

    frames = [_frame(base, index) for index in range(FRAME_COUNT)]
    palette_sample = Image.new("RGB", (base.width * 4, base.height))
    for index, frame in enumerate(frames[::5]):
        palette_sample.paste(frame, (index * base.width, 0))
    palette = palette_sample.convert(
        "P", palette=Image.Palette.ADAPTIVE, colors=128
    )
    indexed_frames = [
        frame.quantize(palette=palette, dither=Image.Dither.NONE)
        for frame in frames
    ]
    destination.parent.mkdir(parents=True, exist_ok=True)
    indexed_frames[0].save(
        destination,
        save_all=True,
        append_images=indexed_frames[1:],
        duration=FRAME_DURATION_MS,
        loop=0,
        disposal=2,
        optimize=True,
    )


def main() -> None:
    for key, filename in EVENT_ANIMATIONS.items():
        _write_animation(
            PHOTOS_DIR / EVENT_PHOTOS[key],
            ANIMATIONS_DIR / filename,
        )


if __name__ == "__main__":
    main()
