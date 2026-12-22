#!/usr/bin/env bash
# Reproduce ONE CI test shard's EXACT file set locally, before pushing.
#
# A shard-only red ("green locally, red in shard 3") happens because the CI
# `test-shard` matrix runs a duration-balanced share of the test files in the tree's
# committed order — a slice/adjacency no ordinary local run reproduces. This runs
# the files `scripts/ci/assign_shards.py` gives the group with the SAME flags the CI shard
# uses (`--doctest-modules`), so the failing shard
# is reproducible on your box.
#
# The leak sentinel runs WARN by default (names any process-global env/cwd
# polluter without failing); set `LEAK_SENTINEL=error` to turn the polluter into
# a hard local failure. It runs serially, the deterministic order that most faithfully
# reproduces an order-dependent shard red; append `-n 4` for CI's worker count on a
# machine dedicated to the run.
#
# Usage:
#   dev/ci-shard.sh <group>                 # one of CI's groups (core_shards.py shards), e.g. 3
#   dev/ci-shard.sh <group> --splits <N>    # a different split count
#   dev/ci-shard.sh 3 -n 4                   # CI's worker count, on a dedicated machine
#   LEAK_SENTINEL=error dev/ci-shard.sh 3    # fail the polluter locally
set -euo pipefail
# PHYSICAL, because `dev/` is reachable through a symlink: a caller that invokes this
# through one gets `..` applied to the LINK's parent, which is a different tree, and
# every path below then resolves nowhere.
cd "$(cd -P "$(dirname "$0")" && pwd)/.."

GROUP="${1:?usage: dev/ci-shard.sh <group 1..N> [--splits N] [extra pytest args]}"
shift

# The shard count's one home; the script imports defusedxml, so it runs in the project environment.
SPLITS="$(uv run python scripts/ci/core_shards.py shards)"
if [ "${1:-}" = "--splits" ]; then
    SPLITS="${2:?--splits needs a value}"
    shift 2
fi

LEAK_MODE="${LEAK_SENTINEL:-warn}"

# Its own statement, so a refusal stops the script instead of becoming an empty argument list.
FILES="$(uv run python scripts/ci/assign_shards.py --splits "${SPLITS}" --group "${GROUP}")"

echo "=== CI shard ${GROUP}/${SPLITS} (assigned files, leak-sentinel=${LEAK_MODE}) ==="
# shellcheck disable=SC2086 # FILES is one path per line; word-splitting it is the point.
exec uv run --group shard pytest --no-header -q \
    -p no:tach \
    --doctest-modules --cov --cov-branch --cov-report= --cov-fail-under=0 \
    -p scripts.ci.leak_sentinel_plugin --leak-sentinel="${LEAK_MODE}" \
    ${FILES} \
    "$@"
