#!/usr/bin/env bash
# Mirror the current `main` tree onto the public GitHub branch.
#
# The public branch is a mirror lineage, not `main`'s full history (the later
# commits contain secrets that GitHub push protection rejects), so its tree is
# rebuilt from `main` on every sync and committed on the previous public tip.
# Updating files is not enough: a file deleted on `main` must be deleted
# from the public tree too, or CI there runs a test that no longer exists (that
# is exactly how the retired frontend contract test kept failing on GitHub).
#
# The rebuild happens in a throwaway worktree, never in the live deployment
# directory, so `config/app.yaml`, `data/`, and the running server are untouched.
#
# The mirror commit is NOT the local `main` commit: it is a new commit whose
# parent is the previous public tip. Releases are automatic: the commit message
# written here is the bump input for the release job that runs after CI and the
# image publish (a `feat:` subject is a minor bump; `!` in a conventional header
# or `BREAKING CHANGE` is a major; anything else is a patch). The workflow
# creates the release tag at the mirrored commit it built, so no local tag
# exists to point outside `github/main`.
#
# Usage:
#   scripts/util/sync_github_tree.sh [--dry-run] [--retry] ["commit message"]
#
# `--retry` creates an empty mirror commit when the tree already matches, so
# GitHub starts CI for a message-only correction. Use it only when no release
# exists for the current mirror tip: after a successful release it mints an
# extra version, because the workflow releases every new mirror commit.
#
# Environment: MAIN_REF (default main), GITHUB_REMOTE (default github),
# GITHUB_BRANCH (default main).
set -euo pipefail

# The one URL/authority renderer: `git fetch`/`git push` echo the whole remote
# (including userinfo or a query token) when they fail, so both go through its
# git_logged() wrapper rather than printing git's raw stderr.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../deploy/url_scrub.sh
. "$SCRIPT_DIR/../deploy/url_scrub.sh"

MAIN_REF="${MAIN_REF:-main}"
GITHUB_REMOTE="${GITHUB_REMOTE:-github}"
GITHUB_BRANCH="${GITHUB_BRANCH:-main}"

DRY_RUN=0
RETRY=0
MESSAGE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --retry) RETRY=1; shift ;;
    -h|--help)
      cat <<'USAGE'
Usage: scripts/util/sync_github_tree.sh [--dry-run] [--retry] ["commit message"]

  --dry-run    verify the mirrored tree would match, push nothing
  --retry      commit even when the tree is unchanged, so CI runs again
               (only when the mirror tip has no release yet)

  The commit message is the release input: the workflow classifies it after CI
  and the image publish (feat: minor, ! in a conventional header: major,
  BREAKING CHANGE: major, else patch).

Environment: MAIN_REF (default main), GITHUB_REMOTE (default github),
GITHUB_BRANCH (default main).
USAGE
      exit 0 ;;
    --) shift; break ;;
    -*) echo "sync_github_tree: unknown option: $1" >&2; exit 2 ;;
    *) break ;;
  esac
done
if [[ $# -gt 0 ]]; then
  MESSAGE="$1"
  shift
fi
if [[ $# -gt 0 ]]; then
  echo "sync_github_tree: unexpected argument: $1" >&2
  exit 2
fi
[ -n "$MESSAGE" ] || MESSAGE="Sync main tree"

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

# The mirror commit is created here, so a missing identity used to surface as
# raw `git commit` output after the worktree was built. `git var` honours
# user.* config and GIT_AUTHOR_*/GIT_COMMITTER_*, so a CI identity is not
# falsely rejected.
if ! git var GIT_AUTHOR_IDENT >/dev/null 2>&1 || ! git var GIT_COMMITTER_IDENT >/dev/null 2>&1; then
  echo "sync_github_tree: configure user.name and user.email for this repository (git config user.name '...' && git config user.email '...')" >&2
  exit 1
fi

git_logged fetch --quiet "$GITHUB_REMOTE" "$GITHUB_BRANCH"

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

tip_before="$(git -C "$TMP" rev-parse HEAD)"
if ! git -C "$TMP" diff --quiet --cached; then
  git -C "$TMP" commit -q -m "$MESSAGE"
elif [[ "$RETRY" == "1" ]]; then
  # The tree is already mirrored, so an ordinary commit is skipped and the
  # public ref never moves - GitHub then starts no CI run and a message-only
  # correction cannot be retried. An empty commit re-triggers CI; the version
  # is still computed from every commit in previous..until, so a bump subject
  # that failed earlier keeps its classification.
  git -C "$TMP" commit --allow-empty -q -m "$MESSAGE"
fi
tip_after="$(git -C "$TMP" rev-parse HEAD)"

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

if [[ "$tip_before" == "$tip_after" ]]; then
  echo "sync_github_tree: $GITHUB_REMOTE/$GITHUB_BRANCH already up to date at $(git -C "$TMP" rev-parse --short HEAD)"
  exit 0
fi
git_logged -C "$TMP" push --quiet "$GITHUB_REMOTE" "HEAD:$GITHUB_BRANCH"
echo "sync_github_tree: pushed $(git -C "$TMP" rev-parse --short HEAD) to $GITHUB_REMOTE/$GITHUB_BRANCH"

