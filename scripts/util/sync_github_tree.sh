#!/usr/bin/env bash
# Mirror the current `main` tree onto the public GitHub branch.
#
# The public branch is an orphan history (the old commits contain secrets that
# GitHub push protection rejects), so it is rebuilt from `main`'s tree on every
# sync. Updating files is not enough: a file deleted on `main` must be deleted
# from the public tree too, or CI there runs a test that no longer exists (that
# is exactly how the retired frontend contract test kept failing on GitHub).
#
# The rebuild happens in a throwaway worktree, never in the live deployment
# directory, so `config/app.yaml`, `data/`, and the running server are untouched.
#
# Usage:
#   scripts/util/sync_github_tree.sh [--dry-run] ["commit message"]
#
# Environment: MAIN_REF (default main), GITHUB_REMOTE (default github),
# GITHUB_BRANCH (default main).
set -euo pipefail

MAIN_REF="${MAIN_REF:-main}"
GITHUB_REMOTE="${GITHUB_REMOTE:-github}"
GITHUB_BRANCH="${GITHUB_BRANCH:-main}"

DRY_RUN=0
MESSAGE="Sync main tree"
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
  shift
fi
if [[ $# -gt 0 ]]; then
  MESSAGE="$1"
fi

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

current="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$current" != "$MAIN_REF" ]]; then
  echo "sync_github_tree: must run on '$MAIN_REF' (currently '$current')" >&2
  exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
  echo "sync_github_tree: working tree is not clean" >&2
  git status --short >&2
  exit 1
fi

git fetch --quiet "$GITHUB_REMOTE" "$GITHUB_BRANCH"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/mw-gh-sync.XXXXXX")"
cleanup() { git worktree remove --force "$TMP" >/dev/null 2>&1 || true; }
trap cleanup EXIT

git worktree add --quiet --detach "$TMP" "$GITHUB_REMOTE/$GITHUB_BRANCH"
# Empty the index, lay down main's tree, then remove every file that main does
# not have. `git add -A` would re-add stale untracked files, so clean first.
git -C "$TMP" rm -r --cached -q .
git -C "$TMP" checkout "$MAIN_REF" -- .
git -C "$TMP" clean -fdxq
git -C "$TMP" add -A

if ! git -C "$TMP" diff --quiet --cached; then
  git -C "$TMP" commit -q -m "$MESSAGE"
fi

mismatch="$(git -C "$TMP" diff --name-status "$MAIN_REF" HEAD)"
if [[ -n "$mismatch" ]]; then
  echo "sync_github_tree: public tree does not match $MAIN_REF:" >&2
  echo "$mismatch" >&2
  exit 1
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "sync_github_tree: dry run - tree matches $MAIN_REF"
  exit 0
fi

git -C "$TMP" push --quiet "$GITHUB_REMOTE" "HEAD:$GITHUB_BRANCH"
echo "sync_github_tree: pushed $(git -C "$TMP" rev-parse --short HEAD) to $GITHUB_REMOTE/$GITHUB_BRANCH"
