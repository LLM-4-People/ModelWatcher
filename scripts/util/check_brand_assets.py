"""Verify the brand asset contract.

The icon set and social card are referenced by filename from four places
(``index.html``, ``manifest.json``, ``sw.js``, and the Open Graph tags). A rename
or a wrongly sized export breaks install prompts, push notifications, or link
previews silently, so this gate checks the files themselves and the references.

The manifest is the owner of the install icon list, so every icon it declares is
resolved against the file on disk. A ``maskable`` icon must also be opaque and
keep every non-background pixel inside the W3C safe circle; otherwise Android
letterboxes the mark inside the launcher plate.

The gate also regenerates every derived asset from ``docs/assets/mark-source.png``
into a temporary tree and compares decoded pixels, so a recoloured or hand-edited
image fails even though its size, format, and references are intact. That is why
``numpy``, ``fonttools``, and ``brotli`` are in the dev tooling (build-time only).

Run standalone (``python3 scripts/util/check_brand_assets.py``) or via
``scripts/tests/test_brand_assets.py``.
"""
import importlib.util
import json
import math
import re
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
DOCS = ROOT / "docs" / "assets"
BRAND_DOC = ROOT / "docs" / "BRAND.md"

# Byte budgets keep the PWA install fast on mobile networks.
MAX_ICON_BYTES = 400_000
MAX_OG_BYTES = 900_000
OG_SIZE = (1200, 630)
OG_IMAGE = "og-image.jpg"

# Redistributed third-party components. The Inter WOFF2 is OFL-1.1, which
# requires its copyright line and license to travel with every copy; the
# vendored Chart.js bundles are MIT, whose permission text lives in the notices
# file. One owner for the required names, consumed by the gate and the tests.
FONT_FILE = "inter-latin-wght-normal.woff2"
FONT_LICENSE = "OFL.txt"
INTER_COPYRIGHT = "The Inter Project Authors (https://github.com/rsms/inter)"
NOTICES = "THIRD_PARTY_NOTICES.md"
NOTICE_DEPENDENCIES = ("Inter", "Chart.js", "chartjs-adapter-date-fns", "date-fns")

# W3C maskable icons: the launcher keeps at least a centred circle of 80% of the
# icon's width visible, so every pixel of the mark must live inside it.
MASKABLE_SAFE_RATIO = 0.8

_SOURCE_FILES = ("index.html", "manifest.json", "sw.js")
_ICON_RE = re.compile(r"icon-(\d+)\.png")
_ASSET_RE = re.compile(r"__STATIC_PREFIX__/([\w.-]+\.(?:png|jpg))")
_SIZES_RE = re.compile(r"(\d+)x(\d+)")

_COMPOSER = None
# Generated images are identical for every candidate tree in one process, so the
# card rendering (which instantiates the Inter variable font) runs once.
_REGENERATED: dict[str, Image.Image] = {}
# JPEG re-encoding can move a decoded channel by a step across Pillow builds.
_JPEG_TOLERANCE = 2


def _composer():
    """Load the composer by path (script run and importlib spec both work)."""
    global _COMPOSER
    if _COMPOSER is None:
        path = Path(__file__).with_name("compose_brand.py")
        spec = importlib.util.spec_from_file_location("compose_brand", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _COMPOSER = module
    return _COMPOSER


def _composer_tagline() -> str:
    """Read the card tagline from its only owner, the composer module."""
    return str(_composer().TAGLINE)


def _generated_assets() -> dict[str, Image.Image]:
    """Regenerate every derived asset into a temp tree, once per process."""
    if _REGENERATED:
        return _REGENERATED
    composer = _composer()
    with tempfile.TemporaryDirectory(prefix="mw-brand-gate-") as tmp:
        frontend = Path(tmp) / "frontend"
        assets = Path(tmp) / "assets"
        frontend.mkdir()
        assets.mkdir()
        master = composer.prepare_master(composer.SOURCE, assets / "mark-master.png")
        composer.build_icons(master, frontend)
        composer.build_og(master, frontend)
        composer.build_banner(master, assets)
        composer.build_social(master, assets)
        names = {
            "icon-32.png": frontend,
            "icon-48.png": frontend,
            "icon-96.png": frontend,
            "icon-192.png": frontend,
            "icon-512.png": frontend,
            "icon-maskable-512.png": frontend,
            "apple-touch-icon-180.png": frontend,
            "badge-96.png": frontend,
            "og-image.jpg": frontend,
            "mark-master.png": assets,
            "readme-banner.png": assets,
            "github-social.png": assets,
        }
        for name, directory in names.items():
            with Image.open(directory / name) as image:
                _REGENERATED[name] = image.copy()
    return _REGENERATED


def _label(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def _image_delta(expected: Image.Image, candidate: Image.Image) -> int:
    """Largest per-channel difference after decoding both images."""
    other = candidate.convert(expected.mode)
    difference = ImageChops.difference(expected, other)
    return max(high for _, high in difference.getextrema())


def _regeneration_errors(frontend: Path) -> list[str]:
    """Every derived asset must equal a fresh build from mark-source.png."""
    try:
        expected = _generated_assets()
    except (ImportError, OSError) as exc:
        return [
            "brand regeneration could not run "
            f"({exc}); install the dev tooling from requirements-dev.txt"
        ]
    errors: list[str] = []
    for name, image in expected.items():
        candidate = (frontend if name in (
            "icon-32.png", "icon-48.png", "icon-96.png", "icon-192.png", "icon-512.png",
            "icon-maskable-512.png", "apple-touch-icon-180.png",
            "badge-96.png", "og-image.jpg",
        ) else DOCS) / name
        if not candidate.exists():
            continue  # the structural checks already name a missing file
        with Image.open(candidate) as actual:
            if actual.size != image.size:
                errors.append(
                    f"{_label(candidate)}: size {actual.size} != regenerated {image.size}"
                )
                continue
            delta = _image_delta(image, actual)
            allowed = _JPEG_TOLERANCE if name.endswith(".jpg") else 0
            if delta > allowed:
                errors.append(
                    f"{_label(candidate)}: differs from a regeneration of "
                    f"docs/assets/mark-source.png (max channel delta {delta})"
                )
    return errors


def _tagline_errors(brand_text: str, tagline: str) -> list[str]:
    """BRAND.md must quote the composer's tagline and name its owner."""
    errors = []
    if tagline not in brand_text:
        errors.append(
            f"docs/BRAND.md: does not quote the composer's TAGLINE {tagline!r}"
        )
    if "TAGLINE" not in brand_text:
        errors.append(
            "docs/BRAND.md: does not name the composer's TAGLINE constant as the owner"
        )
    # The old doc claimed the card matched `app.description`; the two are
    # separate strings (the deployment's meta description is plainer), so the
    # false single-source claim must not come back.
    if "matches `app.description`" in brand_text:
        errors.append(
            "docs/BRAND.md: claims the tagline matches app.description, but it does not"
        )
    return errors


def _read_sources(frontend: Path) -> dict[str, str]:
    return {name: (frontend / name).read_text(encoding="utf-8") for name in _SOURCE_FILES}


_OG_IMAGE_ALT_RE = re.compile(
    r'<meta\s+property="og:image:alt"\s+content="([^"]*)"', re.IGNORECASE
)
_ALT_TAGLINE_PREFIX = "above the tagline "


def _og_alt_errors(html: str, tagline: str) -> list[str]:
    """The social card's alt text must quote the composer's tagline exactly.

    ``og:image:alt`` is what a screen reader and a link unfurler read for the
    preview, so it restates the brand line. It used to spell "and" where the
    tagline uses "&", which no pixel comparison can see.
    """
    match = _OG_IMAGE_ALT_RE.search(html)
    if not match:
        return ["index.html: og:image:alt is missing"]
    alt = match.group(1)
    expected = tagline.replace("&", "&amp;")
    if _ALT_TAGLINE_PREFIX not in alt:
        return [
            "index.html: og:image:alt does not quote the tagline after "
            f"{_ALT_TAGLINE_PREFIX.strip()!r}"
        ]
    clause = alt.split(_ALT_TAGLINE_PREFIX, 1)[1]
    if clause != expected:
        return [
            "index.html: og:image:alt tagline is "
            f"{clause!r}, but the composer's TAGLINE is {expected!r}"
        ]
    return []


def _license_errors(root: Path = ROOT) -> list[str]:
    """Every redistributed third-party component must keep its notice.

    The font is OFL-1.1 and the vendored Chart.js bundles are MIT, so a copy of
    this repository (or its image) must carry both the font's license text and
    the notices file. The vendored bundle names are read from the tree, so a new
    third-party file cannot ship without a notice.
    """
    errors: list[str] = []
    fonts = root / "frontend" / "fonts"
    font = fonts / FONT_FILE
    ofl = fonts / FONT_LICENSE
    if not font.exists():
        errors.append(f"frontend/fonts/{FONT_FILE}: missing (the UI font is self-hosted)")
    if not ofl.exists():
        errors.append(f"frontend/fonts/{FONT_LICENSE}: missing (Inter is OFL-1.1)")
    else:
        text = ofl.read_text(encoding="utf-8")
        if "SIL OPEN FONT LICENSE Version 1.1" not in text:
            errors.append(f"frontend/fonts/{FONT_LICENSE}: does not contain the OFL 1.1 text")
        if INTER_COPYRIGHT not in text:
            errors.append(
                f"frontend/fonts/{FONT_LICENSE}: does not carry the Inter copyright line"
            )

    notices = root / NOTICES
    if not notices.exists():
        errors.append(f"{NOTICES}: missing (redistributed components need their notices)")
        return errors
    text = notices.read_text(encoding="utf-8")
    for dependency in NOTICE_DEPENDENCIES:
        if f"## {dependency}" not in text:
            errors.append(f"{NOTICES}: has no section for {dependency}")
    if f"frontend/fonts/{FONT_LICENSE}" not in text:
        errors.append(f"{NOTICES}: does not link frontend/fonts/{FONT_LICENSE}")
    for path in sorted((root / "frontend" / "js" / "vendor").glob("*.js")):
        if path.name not in text:
            errors.append(f"{NOTICES}: does not cover vendored {path.name}")
    return errors


def _referenced_assets(sources: dict[str, str]) -> set[str]:
    names = {m.group(1) for text in sources.values() for m in _ASSET_RE.finditer(text)}
    if "__OG_IMAGE_URL__" in sources["index.html"]:
        names.add(OG_IMAGE)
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


def _apple_icon_errors(frontend: Path) -> list[str]:
    """The iOS home-screen icon is opaque and exactly 180x180.

    iOS fills a transparent corner with black, which left visible wedges around
    the navy tile. `icon-192.png` is a cutout, so it cannot serve this role.
    """
    path = frontend / "apple-touch-icon-180.png"
    errors = _check_image(path, (180, 180), "PNG",
                          require_alpha=False, max_bytes=MAX_ICON_BYTES)
    if path.exists():
        with Image.open(path) as image:
            if image.convert("RGBA").getchannel("A").getextrema() != (255, 255):
                errors.append(
                    "apple-touch-icon-180.png: must be fully opaque "
                    "(iOS composites transparency on black)"
                )
    return errors


def _icon_name(src: str) -> str:
    """Basename of a manifest src; routes.manifest() appends ?v= at serve time."""
    return Path(src.split("?", 1)[0]).name


def _declared_size(icon: dict) -> tuple[int, int] | None:
    match = _SIZES_RE.fullmatch(str(icon.get("sizes", "")))
    return (int(match.group(1)), int(match.group(2))) if match else None


def _purposes(icon: dict) -> frozenset[str]:
    return frozenset(str(icon.get("purpose", "any")).split())


def _safe_zone(image: Image.Image) -> tuple[int, float, float]:
    """Return (outside_count, outermost_distance, safe_radius) for non-bg pixels.

    The background is the icon's own corner pixel, so a full-bleed field is not
    counted as mark. Pixel centres are measured from the centre of the canvas.
    """
    rgb = image.convert("RGB")
    background = rgb.getpixel((0, 0))
    width, height = rgb.size
    radius = MASKABLE_SAFE_RATIO * min(width, height) / 2
    center_x, center_y = width / 2, height / 2
    pixels = rgb.load()
    outside = 0
    outermost = 0.0
    for y in range(height):
        for x in range(width):
            if pixels[x, y] == background:
                continue
            distance = math.hypot(x + 0.5 - center_x, y + 0.5 - center_y)
            outermost = max(outermost, distance)
            if distance > radius:
                outside += 1
    return outside, outermost, radius


def _manifest_icon_errors(frontend: Path, icon: dict) -> list[str]:
    src = str(icon.get("src") or "")
    if not src:
        return ["manifest.json: an icon entry has no src"]
    name = _icon_name(src)
    path = frontend / name
    if not path.exists():
        return [f"manifest.json: {name} is declared but missing on disk"]

    errors = []
    if path.stat().st_size > MAX_ICON_BYTES:
        errors.append(f"{name}: {path.stat().st_size} bytes exceeds {MAX_ICON_BYTES}")
    with Image.open(path) as image:
        declared = _declared_size(icon)
        if declared and image.size != declared:
            errors.append(
                f"{name}: {image.size[0]}x{image.size[1]} on disk != "
                f"manifest sizes {icon.get('sizes')!r}"
            )
        if "maskable" in _purposes(icon):
            if image.convert("RGBA").getchannel("A").getextrema() != (255, 255):
                errors.append(f"{name}: maskable icon must be fully opaque")
            outside, outermost, radius = _safe_zone(image)
            if outside:
                errors.append(
                    f"{name}: {outside} pixel(s) outside the "
                    f"{MASKABLE_SAFE_RATIO:.0%} safe circle "
                    f"(outermost {outermost:.1f}px > {radius:.1f}px)"
                )
    return errors


def _documentation_errors() -> list[str]:
    """The brand's source, master and README banner are part of the contract."""
    errors: list[str] = []
    expected = {
        "mark-source.png": ((1024, 1024), "RGB"),
        "mark-master.png": (None, "RGBA"),
        "readme-banner.png": ((1280, 400), "RGB"),
        "github-social.png": ((1280, 640), "RGB"),
    }
    for name, (size, mode) in expected.items():
        path = DOCS / name
        if not path.exists():
            errors.append(f"docs/assets/{name}: missing")
            continue
        if path.stat().st_size > MAX_OG_BYTES:
            errors.append(f"docs/assets/{name}: {path.stat().st_size} bytes exceeds {MAX_OG_BYTES}")
        with Image.open(path) as image:
            if image.format != "PNG":
                errors.append(f"docs/assets/{name}: format is {image.format}, expected PNG")
            if size and image.size != size:
                errors.append(f"docs/assets/{name}: size {image.size} != {size}")
            if image.mode != mode:
                errors.append(f"docs/assets/{name}: mode {image.mode} != {mode}")
            if name == "mark-master.png" and image.getchannel("A").getpixel((0, 0)) != 0:
                errors.append("docs/assets/mark-master.png: corner must be transparent")
    readme = ROOT / "README.md"
    if readme.exists() and "readme-banner.png" not in readme.read_text(encoding="utf-8"):
        errors.append("README.md: does not reference docs/assets/readme-banner.png")
    if not BRAND_DOC.exists():
        errors.append("docs/BRAND.md: missing")
    else:
        errors += _tagline_errors(
            BRAND_DOC.read_text(encoding="utf-8"), _composer_tagline()
        )
    return errors


def check(frontend: Path = FRONTEND, root: Path = ROOT) -> list[str]:
    sources = _read_sources(frontend)
    errors: list[str] = _documentation_errors()
    errors += _og_alt_errors(sources["index.html"], _composer_tagline())
    errors += _license_errors(root)

    referenced = _referenced_assets(sources)
    for name in sorted(referenced):
        match = _ICON_RE.fullmatch(name)
        if match:
            size = int(match.group(1))
            errors += _check_image(frontend / name, (size, size), "PNG",
                                   require_alpha=True, max_bytes=MAX_ICON_BYTES)
        elif name == "badge-96.png":
            errors += _check_image(frontend / name, (96, 96), "PNG",
                                   require_alpha=False, max_bytes=MAX_ICON_BYTES)
        elif name == "apple-touch-icon-180.png":
            errors += _apple_icon_errors(frontend)
        elif name.startswith("og-image."):
            if name != OG_IMAGE:
                errors.append(f"{name}: the social card must be {OG_IMAGE} (JPEG)")
                continue
            errors += _check_image(frontend / name, OG_SIZE, "JPEG",
                                   require_alpha=False, max_bytes=MAX_OG_BYTES)

    # A PNG that nothing references is dead weight in the image. An alternate
    # social-card name is worse: it is not the file the OG tags point at.
    on_disk = {p.name for p in frontend.iterdir() if p.suffix.lower() in (".png", ".jpg")}
    for name in sorted(on_disk - referenced):
        if name.startswith("og-image."):
            errors.append(f"{name}: the social card must be {OG_IMAGE} (JPEG)")
        else:
            errors.append(f"{name}: present in frontend/ but never referenced")

    # Every declared icon must exist at the declared size, and a maskable one
    # must survive the launcher's mask without clipping or letterboxing.
    manifest = json.loads((frontend / "manifest.json").read_text(encoding="utf-8"))

    # The install chrome must use the token owner's field colour, not a second
    # hand-copied hex. `--color-surface-900` is the app field in both themes.
    tokens = (frontend / "tokens.css").read_text(encoding="utf-8")
    field_match = re.search(r"--color-surface-900:\s*(#[0-9a-fA-F]{6})\b", tokens)
    if not field_match:
        errors.append("tokens.css: --color-surface-900 is not defined")
    else:
        field = field_match.group(1).lower()
        for key in ("background_color", "theme_color"):
            if str(manifest.get(key, "")).lower() != field:
                errors.append(
                    f"manifest.json: {key} {manifest.get(key)!r} != tokens.css "
                    f"--color-surface-900 {field}"
                )

    icons = [icon for icon in manifest.get("icons", []) if isinstance(icon, dict)]
    for icon in icons:
        errors += _manifest_icon_errors(frontend, icon)

    # The manifest must declare every size an install prompt can ask for.
    declared = {tuple(str(icon.get("sizes", "")).split("x")) for icon in icons}
    for required in (("192", "192"), ("512", "512")):
        if required not in declared:
            errors.append(f"manifest.json: missing {required[0]}x{required[1]} icon")

    # Without a maskable icon Android letterboxes the mark in the launcher plate.
    if not any("maskable" in _purposes(icon) for icon in icons):
        errors.append("manifest.json: no maskable icon declared")

    # The social card must be reachable as an absolute URL.
    html = sources["index.html"]
    if "__OG_IMAGE_URL__" not in html:
        errors.append("index.html: og:image must use __OG_IMAGE_URL__ (absolute URL)")
    if "__SITE_URL__/" not in html:
        errors.append("index.html: og:url must use __SITE_URL__")

    # Structural checks cannot see a recoloured or hand-edited image. Rebuild
    # every derived asset from the one source and compare decoded pixels.
    errors += _regeneration_errors(frontend)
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
