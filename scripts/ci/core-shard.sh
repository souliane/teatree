#!/usr/bin/env bash
# One core shard as CI runs it: the files assign_shards.py deals the group, four workers that each take whole files.
# A worker that exits fails the run at once, naming its test, instead of being replaced. The first shard also collects
# the source doctests, with the arguments the affected-test selection names. Arguments after the group go to pytest.
set -euo pipefail
report="${1:?usage: core-shard.sh <junit report> <group> [pytest args...]}"
group="${2:?missing shard group}"
shift 2
source_doctests=()
if [ "$group" = 1 ]; then
  arguments="$(uv run python -c 'from teatree.quality.affected_tests import SOURCE_DOCTEST_ARGS as a; print(*a, sep="\n")')"
  mapfile -t source_doctests <<< "$arguments"
fi
rm -f -- "$report"
exec bash dev/ci-shard.sh "$group" -n 4 --dist loadfile --max-worker-restart=0 -o timeout=180 \
  --junitxml="$report" "$@" "${source_doctests[@]}"
