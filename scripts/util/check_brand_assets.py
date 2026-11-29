"""Verify the brand asset contract.

The icon set and social card are referenced by filename from four places
(``index.html``, ``manifest.json``, ``sw.js``, and the Open Graph tags). A rename
or a wrongly sized export breaks install prompts, push notifications, or link
previews silently, so this gate checks the files themselves and the references.

Run standalone (``python3 scripts/util/check_brand_assets.py``) or via
``scripts/tests/test_brand_assets.py``.
"""
import json
import re
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"

# Byte budgets keep the PWA install fast on mobile networks.
MAX_ICON_BYTES = 400_000
MAX_OG_BYTES = 900_000
OG_SIZE = (1200, 630)

_SOURCE_FILES = ("index.html", "manifest.json", "sw.js")
_ICON_RE = re.compile(r"icon-(\d+)\.png")
_ASSET_RE = re.compile(r"__STATIC_PREFIX__/([\w.-]+\.(?:png|jpg))")


def _read_sources() -> dict[str, str]:
    return {name: (FRONTEND / name).read_text(encoding="utf-8") for name in _SOURCE_FILES}


def _referenced_assets(sources: dict[str, str]) -> set[str]:
    names = {m.group(1) for text in sources.values() for m in _ASSET_RE.finditer(text)}
    if "__OG_IMAGE_URL__" in sources["index.html"]:
        names.add("og-image.jpg")
    return names


def _check_image(path: Path, expected: tuple[int, int], fmt: str, *,
                 require_alpha: bool, max_bytes: int) -> list[str]:
    errors = []
    if not path.exists():
        return [f"{path.name}: missing"]
    if path.stat().st_size > max_bytes:
        errors.append(f"{path.name}: {path.stat().st_size} bytes exceeds {max_bytes}")
    with Image.open(path) as image:
        if image.format != fmt:
            errors.append(f"{path.name}: format is {image.format}, expected {fmt}")
        if image.size != expected:
            errors.append(f"{path.name}: size {image.size} != {expected}")
        if require_alpha:
            alpha = image.convert("RGBA").getchannel("A")
            width, height = image.size
            corners = [alpha.getpixel(p) for p in (
                (0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1))]
            if any(a != 0 for a in corners):
                errors.append(f"{path.name}: corners are not transparent (icon must be a cutout)")
            center = alpha.getpixel((width // 2, height // 2))
            if center < 200:
                errors.append(f"{path.name}: center is transparent; the mark is missing")
    return errors


def check() -> list[str]:
    sources = _read_sources()
    errors: list[str] = []

    referenced = _referenced_assets(sources)
    for name in sorted(referenced):
        match = _ICON_RE.fullmatch(name)
        if match:
            size = int(match.group(1))
            errors += _check_image(FRONTEND / name, (size, size), "PNG",
                                    require_alpha=True, max_bytes=MAX_ICON_BYTES)
        elif name in ("og-image.png", "og-image.jpg"):
            fmt = "JPEG" if name.endswith(".jpg") else "PNG"
            errors += _check_image(FRONTEND / name, OG_SIZE, fmt,
                                   require_alpha=False, max_bytes=MAX_OG_BYTES)

    # A PNG that nothing references is dead weight in the image.
    on_disk = {p.name for p in FRONTEND.iterdir() if p.suffix.lower() in (".png", ".jpg")}
    for name in sorted(on_disk - referenced):
        errors.append(f"{name}: present in frontend/ but never referenced")

    # The manifest must declare every size an install prompt can ask for.
    manifest = json.loads((FRONTEND / "manifest.json").read_text(encoding="utf-8"))
    declared = {tuple(icon["sizes"].split("x")) for icon in manifest.get("icons", [])}
    for required in (("192", "192"), ("512", "512")):
        if required not in declared:
            errors.append(f"manifest.json: missing {required[0]}x{required[1]} icon")

    # The social card must be reachable as an absolute URL.
    html = sources["index.html"]
    if "__OG_IMAGE_URL__" not in html:
        errors.append("index.html: og:image must use __OG_IMAGE_URL__ (absolute URL)")
    if "__SITE_URL__/" not in html:
        errors.append("index.html: og:url must use __SITE_URL__")

    return errors


def main() -> int:
    errors = check()
    if errors:
        print("Brand asset check FAILED:")
        for error in errors:
            print(f"  - {error}")
        return 1
    print("Brand asset check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
