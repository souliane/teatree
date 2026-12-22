#!/usr/bin/env bash
set -euo pipefail

tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT

mkdir -p dist
uv export --no-hashes --no-dev --no-emit-project -o "$tmp"
uv run cyclonedx-py requirements "$tmp" \
  --pyproject pyproject.toml \
  --of JSON \
  --output-reproducible \
  -o dist/sbom.cdx.json
