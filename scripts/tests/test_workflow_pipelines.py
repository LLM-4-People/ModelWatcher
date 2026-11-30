"""Workflow shell must not close a pipe early while `pipefail` is active.

`grep -q` and `head` exit as soon as they have what they need, which closes the
read end. The producer then gets SIGPIPE: curl exits 23 ("Failed writing body"),
so `set -euo pipefail` fails the step even though the assertion matched. Capture
the body with `curl ... -o file` (or into a variable) and grep the file instead.
"""

import re
from pathlib import Path

WORKFLOW_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"

# `curl ... | anything` - the consumer may close early. `curl ... -o file` has
# no pipe and is the supported form.
CURL_INTO_PIPE = re.compile(r"\bcurl\b.*\|")
# Any early-closing consumer in a pipeline, whoever the producer is.
EARLY_CLOSING_CONSUMER = re.compile(r"\|\s*(?:grep\s+-q|head)\b")


def test_workflows_never_pipe_a_writer_into_an_early_closing_consumer():
    offenders = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if CURL_INTO_PIPE.search(line) or EARLY_CLOSING_CONSUMER.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "pipefail + early-closing consumer fails the step after a successful "
        "match (producer dies with SIGPIPE; curl exits 23). Capture the body "
        "with `curl ... -o <file>` and grep the file:\n" + "\n".join(offenders)
    )
