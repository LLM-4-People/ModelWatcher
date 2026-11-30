"""Contract: the brand assets referenced by the app exist and match their declared form.

The icon set is referenced by filename from index.html, manifest.json, and sw.js.
A rename, a wrong export size, or a lost alpha channel breaks the install prompt,
push notifications, or link previews without any runtime error, so the contract is
checked here instead.

The manifest is the owner of the install icon list: every icon it declares must
exist at the declared size, and a ``maskable`` icon must keep its pixels inside
the 80% safe circle or Android letterboxes the mark inside the launcher plate.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts" / "util" / "check_brand_assets.py"
FRONTEND = ROOT / "frontend"
COPY_SUFFIXES = (".html", ".json", ".js", ".css", ".png", ".jpg")


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_brand_assets", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECK = _load_checker()


@pytest.fixture
def brand_tree(tmp_path):
    """A throwaway copy of the real frontend brand surface, manifest included."""
    tree = tmp_path / "frontend"
    tree.mkdir()
    for asset in FRONTEND.iterdir():
        if asset.is_file() and asset.suffix.lower() in COPY_SUFFIXES:
            shutil.copy(asset, tree / asset.name)
    return tree


def _icons(tree: Path) -> list[dict]:
    return json.loads((tree / "manifest.json").read_text(encoding="utf-8"))["icons"]


def _edit_icons(tree: Path, mutate) -> None:
    path = tree / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    mutate(manifest["icons"])
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _maskable(tree: Path) -> dict:
    return next(icon for icon in _icons(tree) if "maskable" in icon.get("purpose", ""))


def test_brand_assets_contract():
    result = subprocess.run(
        [sys.executable, str(CHECKER)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_clean_brand_tree_passes(brand_tree):
    """The fixture must reproduce the committed assets, or the cases below are blind."""
    assert CHECK.check(brand_tree) == []


def test_declared_icon_missing_on_disk_is_reported(brand_tree):
    icon = _icons(brand_tree)[0]
    name = Path(icon["src"]).name
    (brand_tree / name).unlink()

    errors = "\n".join(CHECK.check(brand_tree))
    assert f"{name} is declared but missing on disk" in errors


def test_declared_size_must_match_real_pixels(brand_tree):
    icon = _icons(brand_tree)[1]
    _edit_icons(brand_tree, lambda icons: icons[1].update(sizes="1024x1024"))

    errors = "\n".join(CHECK.check(brand_tree))
    assert "on disk != manifest sizes" in errors
    assert Path(icon["src"]).name in errors


def test_maskable_pixel_outside_safe_circle_is_reported(brand_tree):
    icon = _maskable(brand_tree)
    path = brand_tree / Path(icon["src"]).name
    image = Image.open(path).convert("RGB")
    image.putpixel((2, 2), (255, 0, 255))
    image.save(path)

    errors = "\n".join(CHECK.check(brand_tree))
    assert "outside the 80% safe circle" in errors


def test_maskable_icon_must_be_opaque(brand_tree):
    icon = _maskable(brand_tree)
    path = brand_tree / Path(icon["src"]).name
    image = Image.open(path).convert("RGBA")
    image.putpixel((10, 10), (*image.getpixel((10, 10))[:3], 0))
    image.save(path)

    errors = "\n".join(CHECK.check(brand_tree))
    assert "maskable icon must be fully opaque" in errors


def test_manifest_field_colour_must_match_the_token_owner(brand_tree):
    """The install chrome cannot carry a second hand-copied field colour."""
    path = brand_tree / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["background_color"] = "#123456"
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    errors = "\n".join(CHECK.check(brand_tree))
    assert "background_color" in errors
    assert "--color-surface-900" in errors


def test_every_derived_asset_matches_a_regeneration():
    """The committed tree is reproducible from docs/assets/mark-source.png.

    This is the positive control for `test_recoloured_icon_is_reported`: the
    comparison is only meaningful while a correct tree passes exactly.
    """
    assert CHECK._regeneration_errors(FRONTEND) == []


def test_recoloured_icon_is_reported(brand_tree):
    """A structurally valid but hand-edited icon must fail the brand gate."""
    path = brand_tree / "icon-192.png"
    with Image.open(path) as source:
        red, green, blue, alpha = source.convert("RGBA").split()
    recoloured = Image.merge("RGBA", (
        red.point(lambda value: min(255, value + 80)),
        green.point(lambda value: max(0, value - 60)),
        blue.point(lambda value: min(255, value + 120)),
        alpha,
    ))
    recoloured.save(path)

    errors = "\n".join(CHECK.check(brand_tree))
    assert "icon-192.png" in errors
    assert "regeneration" in errors


def test_manifest_must_declare_a_maskable_icon(brand_tree):
    _edit_icons(brand_tree, lambda icons: [icon.update(purpose="any") for icon in icons])

    errors = "\n".join(CHECK.check(brand_tree))
    assert "no maskable icon declared" in errors


def test_brand_doc_tagline_is_the_composer_constant():
    """BRAND.md quotes the card tagline; the composer's TAGLINE owns it.

    The old doc claimed the card matched `app.description`, which was false
    (the configured description is a different, plainer string), so the checker
    gates both the quoted value and the ownership claim.
    """
    brand = (ROOT / "docs" / "BRAND.md").read_text(encoding="utf-8")
    tagline = CHECK._composer_tagline()
    assert CHECK._tagline_errors(brand, tagline) == []

    drifted = brand.replace(tagline, "Live stats for AI models")
    assert CHECK._tagline_errors(drifted, tagline), "a changed tagline was not reported"
    assert CHECK._tagline_errors(brand.replace("TAGLINE", "DESCRIPTION"), tagline), \
        "a doc that stops naming the owner constant was not reported"
    assert CHECK._tagline_errors(brand + "\n- Tagline matches `app.description`.\n", tagline), \
        "the false app.description claim was not reported"
