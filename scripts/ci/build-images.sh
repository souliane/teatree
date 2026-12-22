#!/usr/bin/env bash
# Builds the base image and the runtime image on it, tagged by this tree (deploy/image/base-tag.sh, the commit).
#
#   scripts/ci/build-images.sh <registry owner> [--publish]
#
# The images live under ghcr.io/<owner, lower case>/.
# Without --publish nothing is pushed: the base is pulled when main has published its tag, built here otherwise.
# With --publish (main only) the base is always rebuilt, never taken from the registry, and both images are pushed:
# the runtime by commit and as latest. The references, and the runtime digest once pushed, go to the job summary.
set -euo pipefail

prefix="ghcr.io/$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
mode="${2:-}"

base="$(deploy/image/base-tag.sh "$prefix")"
if [ "$mode" = --publish ]; then
  docker build --pull --file deploy/image/Dockerfile.base --tag "$base" .
  docker push "$base"
elif docker pull --quiet "$base" 2>/dev/null; then
  echo "main published $base: its inputs are unchanged, reused"
else
  docker build --file deploy/image/Dockerfile.base --tag "$base" .
fi

digest_of() {
  docker inspect --format '{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}' "$1"
}

base_from="$(digest_of "$base")"
runtime="$prefix/teatree:$(git rev-parse HEAD)"
docker build --file deploy/image/Dockerfile \
  --build-arg "BASE_IMAGE=${base_from:-$base}" \
  --build-arg "FACTORY_REVISION=$(git rev-parse HEAD)" \
  --build-arg "FACTORY_IMAGE_REF=$runtime" \
  --build-arg "FACTORY_CREATED=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --tag "$runtime" .

runtime_digest="built here only, not pushed"
if [ "$mode" = --publish ]; then
  docker push "$runtime"
  docker tag "$runtime" "$prefix/teatree:latest"
  docker push "$prefix/teatree:latest"
  runtime_digest="$(digest_of "$runtime")"
fi

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "| Image | Reference |"
    echo "|---|---|"
    echo "| base | \`$base\` |"
    echo "| runtime | \`$runtime\` |"
    echo "| runtime digest | \`${runtime_digest:?the pushed runtime image has no digest}\` |"
  } >> "$GITHUB_STEP_SUMMARY"
fi
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf 'base=%s\nruntime=%s\n' "$base" "$runtime" >> "$GITHUB_OUTPUT"
fi
