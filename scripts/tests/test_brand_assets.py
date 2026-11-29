"""Contract: the brand assets referenced by the app exist and match their declared form.

The icon set is referenced by filename from index.html, manifest.json, and sw.js.
A rename, a wrong export size, or a lost alpha channel breaks the install prompt,
push notifications, or link previews without any runtime error, so the contract is
checked here instead.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts" / "util" / "check_brand_assets.py"


def test_brand_assets_contract():
    result = subprocess.run(
        [sys.executable, str(CHECKER)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
