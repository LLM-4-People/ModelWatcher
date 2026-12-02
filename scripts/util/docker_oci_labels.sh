#!/usr/bin/env bash
# One owner for the OCI provenance labels on a published image.
#
# Prints newline-separated `key=value` lines for docker/build-push-action's
# `labels:` input (and, when GITHUB_OUTPUT is set, writes them as the `labels`
# step output). The publish workflow and the no-push CI build both invoke this
# script, so neither can drift from the other or from the Dockerfile defaults.
#
# `org.opencontainers.image.description` is deliberately not set here: the
# repository has no description value with an existing owner, so the Dockerfile
# owns the image's default description instead.
# `org.opencontainers.image.licenses` is the project's MIT license (see
# LICENSE); the redistributed third-party components keep their own terms in
# THIRD_PARTY_NOTICES.md, which the image also carries.
# `org.opencontainers.image.created` is omitted because buildx sets it.
set -euo pipefail

sha="${SOURCE_SHA:-${GITHUB_SHA:-}}"
repository="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
ref_type="${GITHUB_REF_TYPE:-}"
ref_name="${GITHUB_REF_NAME:-}"

if [ -z "$sha" ]; then
  echo "SOURCE_SHA (or GITHUB_SHA) is required" >&2
  exit 1
fi
# A branch or tag name, a short prefix, or a hex-shaped non-commit all pass a
# character-only check and would publish a false `sha-` tag and revision label.
# The label names a commit, so require a full commit id.
if ! printf '%s' "$sha" | grep -Eq '^[0-9a-f]{40}$'; then
  echo "SOURCE_SHA must be a full 40-character lowercase hex commit id: $sha" >&2
  exit 1
fi

if [ "$ref_type" = "tag" ] && [ -n "$ref_name" ]; then
  version="$ref_name"
else
  version="sha-${sha:0:12}"
fi

labels="$(
  printf '%s\n' \
    "org.opencontainers.image.revision=$sha" \
    "org.opencontainers.image.source=https://github.com/$repository" \
    "org.opencontainers.image.version=$version" \
    "org.opencontainers.image.title=${GITHUB_REPOSITORY##*/}" \
    "org.opencontainers.image.licenses=MIT"
)"
printf '%s\n' "$labels"

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  {
    echo "labels<<LABELS_EOF"
    printf '%s\n' "$labels"
    echo "LABELS_EOF"
  } >> "$GITHUB_OUTPUT"
fi
