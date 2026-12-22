#!/usr/bin/env bash
# Prints the base image's tag: a hash of every file its build reads and of the build logic itself (this script, the
# build script and the publish workflow), so the tag changes when any of them does.
# Given a repository prefix (for example ghcr.io/<owner>), prints the base image's full reference instead.
set -euo pipefail

cd "$(dirname "$0")/../.."

inputs=(
  .github/workflows/publish-image.yml
  deploy/image/Dockerfile.base
  deploy/image/base-tag.sh
  src/teatree/utils/locked_version.py
  pyproject.toml
  scripts/ci/build-images.sh
  uv-overrides.txt
  uv.lock
)

tag="$(
  for input in "${inputs[@]}"; do
    printf '%s %s\n' "$input" "$(git hash-object --no-filters "$input")"
  done | git hash-object --no-filters --stdin | cut -c1-24
)"

if [ "$#" -gt 0 ]; then
  printf '%s/teatree-base:%s\n' "$1" "$tag"
else
  printf '%s\n' "$tag"
fi
