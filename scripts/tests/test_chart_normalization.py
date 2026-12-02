"""Runs the Node chart regression suite inside the pytest gate.

The source-of-truth assertions live in test_chart_normalization.mjs because they
execute the real frontend modules. This wrapper makes a Node failure fail pytest
instead of requiring a separate manual command.
"""
from pathlib import Path

from _frontend_harness import run_node_script

ROOT = Path(__file__).resolve().parents[2]
NODE_TEST = ROOT / "scripts" / "tests" / "test_chart_normalization.mjs"


def test_chart_regression_suite():
    run_node_script(NODE_TEST, cwd=ROOT)
