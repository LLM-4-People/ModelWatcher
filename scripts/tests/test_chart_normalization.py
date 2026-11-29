"""Runs the Node chart regression suite inside the pytest gate.

The source-of-truth assertions live in test_chart_normalization.mjs because they
execute the real frontend modules. This wrapper makes a Node failure fail pytest
instead of requiring a separate manual command.
"""
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE_TEST = ROOT / "scripts" / "tests" / "test_chart_normalization.mjs"


def test_chart_regression_suite():
    node = shutil.which("node")
    assert node, "Node.js is required to run the frontend chart regression tests"
    proc = subprocess.run(
        [node, str(NODE_TEST)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
