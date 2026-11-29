"""Contract: runtime light-mode tokens match the design-system source.

`frontend/index.html` carries a small :root block so contrast fixes take effect
without a Tailwind rebuild. `frontend/input.css` is the design-system owner and
must carry the same values; this test fails on drift instead of letting the two
surfaces diverge silently.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OVERRIDDEN = (
    "--color-text-muted",
    "--color-text-faint",
    "--chart-label-cc-tps",
    "--chart-label-cc-ttft",
    "--chart-label-cc-uptime",
    "--chart-label-cc-tails",
    "--chart-label-cc-batching",
    "--color-status-online",
    "--color-status-degraded",
    "--color-status-error",
    "--color-status-testing",
    "--color-tier-success",
    "--color-tier-warn",
    "--color-tier-teal",
    "--color-notif-offline",
    "--color-notif-recovered",
    "--color-notif-degraded",
    "--color-notif-added",
    "--color-notif-removed",
)


def _root_declarations(text: str) -> dict[str, str]:
    """Declarations from the first light-mode :root block only."""
    block = re.search(r":root\s*\{(.*?)\}", text, re.S)
    assert block, "missing :root block"
    return {
        name: value.strip().lower()
        for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block.group(1))
    }


def test_runtime_tokens_match_input_css():
    html_tokens = _root_declarations((ROOT / "frontend" / "index.html").read_text())
    css_tokens = _root_declarations((ROOT / "frontend" / "input.css").read_text())
    mismatches = []
    for name in OVERRIDDEN:
        runtime = html_tokens.get(name)
        source = css_tokens.get(name)
        if runtime is None:
            mismatches.append(f"{name}: missing from index.html")
        elif source is None:
            mismatches.append(f"{name}: missing from input.css")
        elif runtime != source:
            mismatches.append(f"{name}: index.html={runtime} input.css={source}")
    assert not mismatches, "Design token drift: " + "; ".join(mismatches)
