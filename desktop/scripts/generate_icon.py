"""Generate the Egg Relay desktop icon assets with Pillow.

Outputs (under ``desktop/resources/`` by default):
    icon.png  256x256 RGBA
    icon.ico  multi-resolution Windows icon (16, 32, 48, 64, 128, 256)

The artwork is an original, copyright-clean design: a rounded blue gradient
tile with a white abstract egg containing a small relay node graph.

Usage:
    python desktop/scripts/generate_icon.py
    python desktop/scripts/generate_icon.py --output-dir desktop/resources
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

# Supersampling scale keeps edges crisp when downscaled to small icon sizes.
_CANVAS = 1024
_ICO_SIZES = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]

_TOP_LEFT_RGB = (79, 142, 247)  # #4F8EF7
_BOTTOM_RIGHT_RGB = (29, 78, 216)  # #1D4ED8
_NODE_RGB = (23, 67, 188)  # #1743BC


def _build_gradient_tile(size: int, radius: int) -> Image.Image:
    """Create a rounded tile filled with a diagonal blue gradient."""
    gradient = Image.new("RGB", (size, size))
    pixels = gradient.load()
    for y in range(size):
        for x in range(size):
            # Smooth diagonal interpolation from top-left to bottom-right.
            t = (x + y) / float(2 * (size - 1))
            r = round(_TOP_LEFT_RGB[0] + (_BOTTOM_RIGHT_RGB[0] - _TOP_LEFT_RGB[0]) * t)
            g = round(_TOP_LEFT_RGB[1] + (_BOTTOM_RIGHT_RGB[1] - _TOP_LEFT_RGB[1]) * t)
            b = round(_TOP_LEFT_RGB[2] + (_BOTTOM_RIGHT_RGB[2] - _TOP_LEFT_RGB[2]) * t)
            pixels[x, y] = (r, g, b)

    mask = Image.new("L", (size, size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)

    tile = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    tile.paste(gradient, (0, 0), mask)
    return tile


def _egg_points(cx: float, cy: float, rx: float, ry: float, steps: int = 240):
    """Return polygon points for an egg shape (narrow top, wide bottom)."""
    import math

    points = []
    for i in range(steps):
        angle = 2.0 * math.pi * i / steps
        # y in [-1, 1]; horizontal radius grows towards the bottom.
        y = -math.cos(angle)
        width_factor = 0.74 + 0.20 * ((y + 1.0) / 2.0)
        x = math.sin(angle) * width_factor
        points.append((cx + x * rx, cy + y * ry))
    return points


def _render_icon(size: int = _CANVAS) -> Image.Image:
    """Render the full-resolution Egg Relay icon."""
    tile = _build_gradient_tile(size, radius=int(size * 0.23))
    draw = ImageDraw.Draw(tile)

    cx = size * 0.5
    cy = size * 0.5
    rx = size * 0.285
    ry = size * 0.37

    # White egg silhouette.
    egg = _egg_points(cx, cy - size * 0.01, rx, ry)
    draw.polygon(egg, fill=(255, 255, 255, 255))

    # Relay graph carved in tile blue: three nodes connected in a triangle.
    line_width = max(2, int(size * 0.034))
    top = (cx, cy - size * 0.155)
    left = (cx - size * 0.125, cy + size * 0.085)
    right = (cx + size * 0.125, cy + size * 0.085)
    for start, end in ((top, left), (top, right), (left, right)):
        draw.line([start, end], fill=_NODE_RGB + (255,), width=line_width)
    # Round the joints by stamping circles at each vertex and midpoint.
    for px, py in (top, left, right):
        r = line_width * 0.5
        draw.ellipse((px - r, py - r, px + r, py + r), fill=_NODE_RGB + (255,))

    node_radius = size * 0.048
    for px, py in (top, left, right):
        draw.ellipse(
            (px - node_radius, py - node_radius, px + node_radius, py + node_radius),
            fill=(255, 255, 255, 255),
        )
        inner = node_radius * 0.45
        draw.ellipse(
            (px - inner, py - inner, px + inner, py + inner),
            fill=_NODE_RGB + (255,),
        )

    if size != 256:
        return tile.resize((256, 256), Image.Resampling.LANCZOS)
    return tile


def generate_icon_assets(output_dir: Path) -> tuple[Path, Path]:
    """Generate ``icon.png`` and ``icon.ico`` under ``output_dir``."""
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    master = _render_icon(_CANVAS)
    png_image = master.resize((256, 256), Image.Resampling.LANCZOS)

    png_path = target_dir / "icon.png"
    png_image.save(png_path, format="PNG", optimize=True)

    ico_path = target_dir / "icon.ico"
    master.save(ico_path, format="ICO", sizes=_ICO_SIZES)

    return png_path, ico_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Egg Relay icon assets")
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent.parent / "resources"),
        help="Directory to write icon.png and icon.ico into.",
    )
    args = parser.parse_args(argv)
    png_path, ico_path = generate_icon_assets(Path(args.output_dir))
    print(f"[generate_icon] wrote {png_path}")
    print(f"[generate_icon] wrote {ico_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
