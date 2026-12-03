#!/usr/bin/env python3
"""Compose every brand asset from the one generated mark.

Pipeline
--------
``docs/assets/mark-source.png`` is the raw image-model output (navy field).
``docs/assets/mark-master.png`` is the keyed, dilated, cropped mark (RGBA).
The icons, maskable icon, push badge, Open Graph card, GitHub social card and
README banner are all derived from that master or drawn from the same geometry,
so a change to the mark is one command rather than eight hand edits.

Run ``python3 scripts/util/compose_brand.py`` (all outputs) or
``--only master,icons,og,banner,social``.  Needs Pillow and, for the card's
Inter setting, fontTools + brotli (build-time only; the app does not need them).

Text is always typeset, never generated: the social card uses the self-hosted
Inter variable font, converted to static instances in a temp directory.
"""
from __future__ import annotations

import argparse
import math
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, PngImagePlugin

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
ASSETS = ROOT / "docs" / "assets"
SOURCE = ASSETS / "mark-source.png"
MASTER = ASSETS / "mark-master.png"

def _token_hex(name: str) -> tuple[int, int, int]:
    """Read one colour from the design-token owner (frontend/tokens.css)."""
    import re

    text = (FRONTEND / "tokens.css").read_text(encoding="utf-8")
    match = re.search(rf"{re.escape(name)}:\s*#([0-9a-fA-F]{{6}})\b", text)
    if not match:
        raise SystemExit(f"compose_brand: {name} is not defined in frontend/tokens.css")
    raw = match.group(1)
    return tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))


FIELD = _token_hex("--color-surface-900")
FIELD_TUPLE = (*FIELD, 255)
CYAN = (34, 211, 238)
AQUA = (45, 212, 191)
TEXT = (226, 232, 240)
MUTED = (148, 163, 184)

TILE_RADIUS_RATIO = 0.22
MARK_WIDTH_RATIO = 0.90
MASKABLE_SAFE_RATIO = 0.80
# The card tagline (social card, README banner, GitHub card). This constant is
# its only owner: `docs/BRAND.md` quotes it and `check_brand_assets.py` fails if
# the two disagree. It is *not* `app.description` — that is the deployment's
# plain meta description (config/app.yaml), which is allowed to differ.
TAGLINE = "Live stats & benchmarks for AI models"
WORDMARK = "ModelWatcher"


def _hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _gradient(size: tuple[int, int], left: tuple[int, int, int],
              right: tuple[int, int, int]) -> Image.Image:
    """One-pixel-tall horizontal ramp, resized to size."""
    width, height = size
    ramp = Image.new("RGBA", (width, 1))
    for x in range(width):
        t = x / max(1, width - 1)
        pixel = tuple(round(left[i] + (right[i] - left[i]) * t) for i in range(3))
        ramp.putpixel((x, 0), (*pixel, 255))
    return ramp.resize((width, height), Image.NEAREST)


def _bezier(p0, p1, p2, p3, steps: int):
    out = []
    for i in range(steps + 1):
        t = i / steps
        m = 1.0 - t
        out.append((
            m ** 3 * p0[0] + 3 * m * m * t * p1[0] + 3 * m * t * t * p2[0] + t ** 3 * p3[0],
            m ** 3 * p0[1] + 3 * m * m * t * p1[1] + 3 * m * t * t * p2[1] + t ** 3 * p3[1],
        ))
    return out


def _almond(cx: float, cy: float, width: float, height: float, steps: int = 160):
    """A pointed almond: two cubic arcs meeting at sharp left/right corners."""
    left, right = (cx - width / 2, cy), (cx + width / 2, cy)
    top = _bezier(left, (cx - width * 0.22, cy - height * 0.66),
                  (cx + width * 0.22, cy - height * 0.66), right, steps)
    bottom = _bezier(right, (cx + width * 0.22, cy + height * 0.66),
                     (cx - width * 0.22, cy + height * 0.66), left, steps)
    return top + bottom[1:]


def prepare_master(source: Path = SOURCE, master: Path = MASTER) -> Image.Image:
    """Key the navy field out of the generated source, thicken, crop, save."""
    src = Image.open(source).convert("RGB")
    import numpy as np

    pixels = np.asarray(src).astype(np.float32)
    border = np.concatenate([
        pixels[:24].reshape(-1, 3), pixels[-24:].reshape(-1, 3),
        pixels[:, :24].reshape(-1, 3), pixels[:, -24:].reshape(-1, 3),
    ])
    background = np.median(border, axis=0)
    delta = pixels - background
    alpha = np.clip((delta.max(axis=2) - 6.0) / 90.0, 0.0, 1.0)
    colour = np.zeros_like(pixels)
    inside = alpha > 1e-3
    colour[inside] = background + delta[inside] / alpha[inside][:, None]
    mark = Image.fromarray(np.dstack([
        np.clip(colour, 0, 255).astype(np.uint8),
        (alpha * 255).astype(np.uint8),
    ]), "RGBA")
    # One modest dilation restores the stroke weight the gradient ramp softens.
    mark.putalpha(mark.getchannel("A").filter(ImageFilter.MaxFilter(5)))
    mark = mark.crop(mark.getbbox())
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "scripts/util/compose_brand.py")
    info.add_text("Source", "docs/assets/mark-source.png")
    info.add_text("Palette", f"{_hex(CYAN)} -> {_hex(AQUA)} on {_hex(FIELD)}")
    master.parent.mkdir(parents=True, exist_ok=True)
    mark.save(master, pnginfo=info)
    return mark


def _tile(size: int, opaque: bool = False) -> Image.Image:
    canvas = Image.new("RGBA", (size, size), FIELD_TUPLE if opaque else (0, 0, 0, 0))
    if not opaque:
        radius = round(size * TILE_RADIUS_RATIO)
        ImageDraw.Draw(canvas).rounded_rectangle(
            [0, 0, size - 1, size - 1], radius=radius, fill=FIELD_TUPLE)
    return canvas


def _paste_mark(canvas: Image.Image, mark: Image.Image, width: int) -> None:
    scaled = mark.resize((width, max(1, round(mark.height * width / mark.width))),
                         Image.LANCZOS)
    canvas.alpha_composite(scaled, ((canvas.width - scaled.width) // 2,
                                    (canvas.height - scaled.height) // 2))


def _small_mark(size: int) -> Image.Image:
    """The 32/48/96 simplified drawing: eye, iris ring, pupil. No radar."""
    scale = 8
    big = size * scale
    mask = Image.new("L", (big, big), 0)
    draw = ImageDraw.Draw(mask)
    width, height = big * 0.72, big * 0.40
    cx = cy = big / 2
    stroke = max(2, round(big * 0.055))
    outline = _almond(cx, cy, width, height, steps=200)
    draw.line([*outline, outline[0]], fill=255, width=stroke, joint="curve")
    iris = big * 0.115
    draw.ellipse([cx - iris, cy - iris, cx + iris, cy + iris],
                 outline=255, width=max(2, round(big * 0.045)))
    pupil = big * 0.055
    draw.ellipse([cx - pupil, cy - pupil, cx + pupil, cy + pupil], fill=0)
    mask = mask.resize((size, size), Image.LANCZOS)
    canvas = _tile(size)
    canvas.paste(_gradient((size, size), CYAN, AQUA), (0, 0), mask)
    return canvas


def _visible_radius(rgb: Image.Image) -> float:
    """Farthest pixel that differs from the corner colour, as the checker measures."""
    import numpy as np

    pixels = np.asarray(rgb)
    background = pixels[0, 0]
    ys, xs = np.nonzero(np.any(pixels != background, axis=2))
    if not len(xs):
        return 0.0
    return float(np.max(np.hypot(xs + 0.5 - rgb.width / 2,
                                 ys + 0.5 - rgb.height / 2)))


def _maskable_width(master: Image.Image) -> int:
    """Scale the composited mark until its visible extent is inside the safe circle.

    The alpha bbox includes a faint glow whose corners are invisible after
    compositing; measuring the RGB difference (exactly what the launcher mask
    and the checker care about) puts the visible mark as large as the safe
    circle allows instead of leaving the glow's margin empty.
    """
    safe = 512 * MASKABLE_SAFE_RATIO / 2 - 4
    width = round(512 * MARK_WIDTH_RATIO)
    for _ in range(3):
        probe = _tile(512, opaque=True)
        _paste_mark(probe, master, width)
        visible = _visible_radius(probe.convert("RGB"))
        if visible <= 0:
            break
        width = max(1, round(width * safe / visible))
    return width


def build_icons(master: Image.Image, frontend: Path = FRONTEND) -> None:
    master512 = _tile(512)
    _paste_mark(master512, master, round(512 * MARK_WIDTH_RATIO))
    master512.save(frontend / "icon-512.png", optimize=True)
    master512.resize((192, 192), Image.LANCZOS).save(frontend / "icon-192.png", optimize=True)
    for size in (32, 48, 96):
        _small_mark(size).save(frontend / f"icon-{size}.png", optimize=True)

    maskable = _tile(512, opaque=True)
    _paste_mark(maskable, master, _maskable_width(master))
    maskable = maskable.convert("RGB")
    maskable.save(frontend / "icon-maskable-512.png", optimize=True)
    # iOS composites transparency on black, so an apple-touch icon must be
    # opaque. It reuses the maskable tile (mark already inside the safe circle)
    # downscaled to the 180px size iOS asks for.
    maskable.resize((180, 180), Image.LANCZOS).save(
        frontend / "apple-touch-icon-180.png", optimize=True
    )

    badge = Image.new("L", (96 * 4, 96 * 4), 0)
    draw = ImageDraw.Draw(badge)
    points = _almond(96 * 2, 96 * 2, 84 * 4, 46 * 4, steps=240)
    draw.polygon(points, fill=255)
    pupil = 9 * 4
    draw.ellipse([96 * 2 - pupil, 96 * 2 - pupil, 96 * 2 + pupil, 96 * 2 + pupil], fill=0)
    badge = badge.resize((96, 96), Image.LANCZOS)
    white = Image.new("RGBA", (96, 96), (255, 255, 255, 0))
    white.putalpha(badge)
    white.save(frontend / "badge-96.png", optimize=True)


def _fonts(directory: Path) -> dict[int, Path]:
    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib.instancer import instantiateVariableFont
    except ImportError as exc:  # pragma: no cover - build-time guidance
        raise SystemExit(
            "compose_brand: the social card needs fontTools and brotli "
            "(pip install fonttools brotli); they are build-time only."
        ) from exc
    source = FRONTEND / "fonts" / "inter-latin-wght-normal.woff2"
    paths: dict[int, Path] = {}
    for weight in (400, 700):
        font = TTFont(source)
        font.flavor = None
        instance = instantiateVariableFont(font, {"wght": weight})
        path = directory / f"Inter-{weight}.ttf"
        instance.save(path)
        paths[weight] = path
    return paths


def _radial_glow(size: tuple[int, int], center: tuple[float, float],
                 radius: float, strength: int) -> Image.Image:
    import numpy as np

    width, height = size
    yy, xx = np.mgrid[0:height, 0:width]
    distance = np.hypot(xx - center[0], yy - center[1])
    alpha = (np.clip(1 - distance / radius, 0, 1) ** 2 * strength).astype(np.uint8)
    layer = np.zeros((height, width, 4), dtype=np.uint8)
    layer[..., 0], layer[..., 1], layer[..., 2] = CYAN
    layer[..., 3] = alpha
    return Image.fromarray(layer, "RGBA")


def _grid(canvas: Image.Image, step: int, alpha: int) -> None:
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for x in range(0, canvas.width, step):
        draw.line([(x, 0), (x, canvas.height)], fill=(30, 41, 59, alpha), width=1)
    for y in range(0, canvas.height, step):
        draw.line([(0, y), (canvas.width, y)], fill=(30, 41, 59, alpha), width=1)
    canvas.alpha_composite(overlay)


def _radar(canvas: Image.Image, center: tuple[float, float], radii: list[float],
           sweep: float, unit: float) -> None:
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    cx, cy = center
    line = max(1, round(unit))
    for radius in radii:
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius],
                     outline=(*CYAN, 44), width=line)
    outer = radii[-1]
    for angle in range(0, 360, 15):
        a = math.radians(angle)
        inner = outer - 18 * unit
        draw.line([(cx + inner * math.cos(a), cy + inner * math.sin(a)),
                   (cx + outer * math.cos(a), cy + outer * math.sin(a))],
                  fill=(*CYAN, 58), width=line)
    nodes = []
    for angle in (10, 70, 130, 190, 250, 310):
        a = math.radians(angle)
        nodes.append((cx + radii[2] * math.cos(a), cy + radii[2] * math.sin(a)))
    draw.line([*nodes, nodes[0]], fill=(*CYAN, 34), width=line)
    glow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    for px, py in nodes:
        r = 5 * unit
        gdraw.ellipse([px - r, py - r, px + r, py + r], fill=(*CYAN, 120))
    overlay.alpha_composite(glow.filter(ImageFilter.GaussianBlur(4 * unit)))
    for px, py in nodes:
        r = 2.6 * unit
        draw.ellipse([px - r, py - r, px + r, py + r], fill=(*CYAN, 230))
    sweep_rad = math.radians(sweep)
    draw.pieslice([cx - outer, cy - outer, cx + outer, cy + outer],
                  sweep - 7, sweep + 7, fill=(*CYAN, 16))
    draw.line([(cx + 40 * unit * math.cos(sweep_rad), cy + 40 * unit * math.sin(sweep_rad)),
               (cx + outer * math.cos(sweep_rad), cy + outer * math.sin(sweep_rad))],
              fill=(*CYAN, 120), width=max(1, round(2 * unit)))
    blip = radii[2] * 0.74
    bx, by = cx + blip * math.cos(sweep_rad), cy + blip * math.sin(sweep_rad)
    halo = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    hdraw = ImageDraw.Draw(halo)
    r = 9 * unit
    hdraw.ellipse([bx - r, by - r, bx + r, by + r], fill=(*CYAN, 150))
    overlay.alpha_composite(halo.filter(ImageFilter.GaussianBlur(3 * unit)))
    r = 3 * unit
    draw.ellipse([bx - r, by - r, bx + r, by + r], fill=(255, 255, 255, 235))
    canvas.alpha_composite(overlay)


def _wordmark(canvas: Image.Image, x: float, baseline: float, size: float,
              description_size: float, unit: float, fonts: dict[int, Path]) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.text((x, baseline), WORDMARK, font=ImageFont.truetype(fonts[700], size),
              fill=(*TEXT, 255), anchor="ls")
    rule_y = baseline + 18 * unit
    draw.rectangle([x, rule_y, x + 120 * unit, rule_y + 2 * unit],
                   fill=(*CYAN, 170))
    draw.text((x, baseline + 60 * unit), TAGLINE,
              font=ImageFont.truetype(fonts[400], description_size),
              fill=(*MUTED, 255), anchor="ls")


def _lockup(size: tuple[int, int], master: Image.Image, *, mark_width: int,
            radar_center: tuple[float, float], radar_radii: list[float],
            text_x: float, baseline: float, word_size: int,
            description_size: int) -> Image.Image:
    """One composition for every card: mark, wordmark, and radar field.

    Coordinates are in final pixels; the 2x supersampling factor lives here so a
    new card is a parameter change, not a copied drawing.
    """
    unit = 2
    width, height = size
    canvas = Image.new("RGBA", (width * unit, height * unit), FIELD_TUPLE)
    cx, cy = radar_center[0] * unit, radar_center[1] * unit
    canvas.alpha_composite(_radial_glow(canvas.size, (cx, cy),
                                        radar_radii[-1] * 1.9 * unit, 22))
    _grid(canvas, 40 * unit, 16)
    _radar(canvas, (cx, cy), [r * unit for r in radar_radii], 250.0, unit)
    mark = master.resize((mark_width * unit,
                          round(master.height * mark_width * unit / master.width)),
                         Image.LANCZOS)
    canvas.alpha_composite(mark, (72 * unit, round(cy - mark.height / 2)))
    # One owner for the static font instances: the temp directory lives only
    # for this card, so a render leaves no mw-brand-* directory behind.
    with tempfile.TemporaryDirectory(prefix="mw-brand-") as tmp:
        _wordmark(canvas, text_x * unit, baseline * unit, word_size * unit,
                  description_size * unit, unit, _fonts(Path(tmp)))
    return canvas.convert("RGB").resize(size, Image.LANCZOS)


def build_og(master: Image.Image, frontend: Path = FRONTEND) -> None:
    card = _lockup((1200, 630), master, mark_width=200,
                   radar_center=(1055, 315), radar_radii=[80, 150, 220, 290],
                   text_x=296, baseline=300, word_size=64, description_size=25)
    card.save(frontend / "og-image.jpg", quality=92, optimize=True, progressive=True)


def build_banner(master: Image.Image, assets: Path = ASSETS) -> None:
    card = _lockup((1280, 400), master, mark_width=180,
                   radar_center=(1140, 200), radar_radii=[50, 110, 170, 230],
                   text_x=270, baseline=195, word_size=52, description_size=20)
    card.save(assets / "readme-banner.png", optimize=True)


def build_social(master: Image.Image, assets: Path = ASSETS) -> None:
    """GitHub's repository social preview is uploaded at 1280x640."""
    card = _lockup((1280, 640), master, mark_width=210,
                   radar_center=(1110, 320), radar_radii=[80, 150, 220, 290],
                   text_x=316, baseline=300, word_size=68, description_size=26)
    card.save(assets / "github-social.png", optimize=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", default="master,icons,og,banner,social",
                        help="comma-separated: master,icons,og,banner,social")
    args = parser.parse_args()
    wanted = {part.strip() for part in args.only.split(",") if part.strip()}
    master = prepare_master() if "master" in wanted else Image.open(MASTER)
    if "icons" in wanted:
        build_icons(master)
    if "og" in wanted:
        build_og(master)
    if "banner" in wanted:
        build_banner(master)
    if "social" in wanted:
        build_social(master)
    print(f"brand assets composed: {', '.join(sorted(wanted))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
