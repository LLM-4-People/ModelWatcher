#!/usr/bin/env python3
"""Commit-scoped CI verification: one owner for the release and image gates.

A version is never created for a commit CI has not verified, and `latest` (the
tag image-mode hosts follow) never moves for one. `workflow_run.conclusion`
alone cannot prove either for a manual dispatch, so both callers ask GitHub
about the commit itself through this script.

The queries are unchanged from the gate this replaces:

- the CI workflow's runs for the commit's ``head_sha``; the newest completed,
  successful ``push``/``workflow_dispatch`` run is the evidence (a
  ``pull_request`` run is review evidence for unmerged code),
- every job that run reports is completed and successful,
- every one of those job names has a completed, successful GitHub Actions check
  run in the same check suite (a same-named job from another workflow or a
  third-party app cannot satisfy it).

Exit codes: ``0`` verified, ``1`` not verified (a definite negative), ``2`` an
API/query error, so a caller can distinguish "CI is red or missing" from "GitHub
could not tell us". ``--mode release`` refuses to create a version on either
non-zero code; ``--mode build`` lets the caller degrade to a sha-only image with
a visible warning instead of failing the publish.

Standard library only; ``gh`` supplies the authenticated API calls.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

API_TIMEOUT_SECONDS = 120


class UnverifiedCI(Exception):
    """A definite negative: the commit has no green CI evidence."""


class VerificationError(Exception):
    """GitHub could not be asked, or answered with unusable data."""


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:400]


def gh_api(path: str) -> object:
    """Run one paginated `gh api` query and return the slurped JSON pages."""
    try:
        result = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", path],
            capture_output=True,
            text=True,
            timeout=API_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VerificationError(f"gh api {path} could not run: {_one_line(exc)}") from exc
    if result.returncode != 0:
        detail = _one_line(result.stderr) or _one_line(result.stdout) or f"exit {result.returncode}"
        raise VerificationError(f"gh api {path} failed (exit {result.returncode}): {detail}")
    try:
        document = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise VerificationError(f"gh api {path} returned invalid JSON: {_one_line(exc)}") from exc
    if not isinstance(document, list):
        raise VerificationError(f"gh api {path} did not return paginated JSON")
    return document


def _pages(pages: object, key: str) -> list[dict]:
    """Flatten `--paginate --slurp` pages of {"<key>": [...]} objects."""
    items: list[dict] = []
    if not isinstance(pages, list):
        return items
    for page in pages:
        if not isinstance(page, dict):
            continue
        values = page.get(key)
        if isinstance(values, list):
            items.extend(value for value in values if isinstance(value, dict))
    return items


def _select_run(pages: object, sha: str) -> dict | None:
    runs = [
        run for run in _pages(pages, "workflow_runs")
        if run.get("head_sha") == sha
        and run.get("event") in ("push", "workflow_dispatch")
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    ]
    if not runs:
        return None
    return max(runs, key=lambda run: (str(run.get("run_started_at") or ""), run.get("id") or 0))


def _successful_checks(pages: object, suite_id: int) -> set[str]:
    return {
        str(check.get("name"))
        for check in _pages(pages, "check_runs")
        if (check.get("check_suite") or {}).get("id") == suite_id
        and (check.get("app") or {}).get("slug") == "github-actions"
        and check.get("status") == "completed"
        and check.get("conclusion") == "success"
        and check.get("name")
    }


def verify(repo: str, sha: str) -> int:
    """Return the verifying CI run id, or raise a definite/API failure."""
    runs = gh_api(f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={sha}&per_page=100")
    run = _select_run(runs, sha)
    if run is None:
        raise UnverifiedCI(f"{sha} has no completed successful CI run")
    run_id = run.get("id")
    if not isinstance(run_id, int):
        raise VerificationError(f"CI run for {sha} has no numeric id")
    suite_id = run.get("check_suite_id")
    if not isinstance(suite_id, int):
        raise UnverifiedCI(f"CI run {run_id} for {sha} reports no check suite")

    jobs = _pages(
        gh_api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"),
        "jobs",
    )
    names = [str(job.get("name")) for job in jobs if job.get("name")]
    failed = [
        str(job.get("name"))
        for job in jobs
        if job.get("status") != "completed" or job.get("conclusion") != "success"
    ]
    if not names or failed:
        shown = ", ".join(failed) or "no jobs reported"
        raise UnverifiedCI(
            f"CI run {run_id} for {sha} did not complete every job successfully: {shown}"
        )

    checks = gh_api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
    ok = _successful_checks(checks, suite_id)
    if not ok:
        raise UnverifiedCI(f"{sha} has no completed successful GitHub Actions check run")
    missing = [name for name in names if name not in ok]
    if missing:
        raise UnverifiedCI(f"{sha} has no green check run for: {', '.join(missing)}")
    return run_id


def _write_output(path: str | None, verified: bool, reason: str) -> None:
    if not path:
        return
    # Job names come from the workflow, which is repository text, but this is a
    # step-output file: collapse newlines so a name can never inject a second
    # output line.
    Path(path).write_text(
        f"verified={'true' if verified else 'false'}\nreason={_one_line(reason)}\n",
        encoding="utf-8",
    )


def _summary(message: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(message + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify a commit's CI run before publishing or releasing.")
    parser.add_argument("--mode", choices=("release", "build"), required=True)
    parser.add_argument("--sha", default=os.environ.get("SOURCE_SHA"))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--github-output", help="write verified/reason step outputs here")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.repo or not args.sha:
        message = "repository and commit SHA are required (--repo/--sha or GITHUB_REPOSITORY/SOURCE_SHA)"
        _write_output(args.github_output, False, "api-error")
        print(f"::error::{message}" if args.mode == "release" else message, file=sys.stderr)
        return 2

    try:
        run_id = verify(args.repo, args.sha)
    except UnverifiedCI as exc:
        _write_output(args.github_output, False, str(exc))
        if args.mode == "release":
            print(f"::error::{exc}")
            print("A release is refused for a commit whose checks are missing, pending, or red.", file=sys.stderr)
        else:
            print(f"CI not verified: {exc}", file=sys.stderr)
        return 1
    except VerificationError as exc:
        _write_output(args.github_output, False, "api-error")
        level = "::error::" if args.mode == "release" else ""
        print(f"{level}{exc}", file=sys.stderr if args.mode != "release" else sys.stdout)
        return 2

    _write_output(args.github_output, True, f"CI run {run_id}")
    print(f"CI run {run_id} passed for {args.sha}; every job has a green check run.")
    _summary(f"CI run {run_id} passed for `{args.sha}`; every job has a green check run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
