#!/usr/bin/env bash
# Populate $PREK_HOME with the hook repos BEFORE the gate that needs them runs.
#
# prek clones every remote `repo:` in its config on a cold store, anonymously, from
# github.com — including for a `prek run <one-local-hook-id>`, so a lane selecting only
# `language: system` hooks is exposed exactly like a whole-tree one. github.com throttles
# that fetch by source address ("GitHub is temporarily limiting some unauthenticated
# downloads ... Please retry later or authenticate"), and prek reports the refusal as a
# failed lint job, so a reader cannot tell that their branch was fine.
#
# The cached store is the fix; this is the cold-start half it structurally cannot cover —
# a first run on a new cache key, or a new runner, still has to clone once. Retrying is
# what github.com's own message asks for, and it is the only credential-free option:
# authenticating needs a CI/CD variable, and mirroring the hook repos would put the
# mirror's URL inside .pre-commit-config.yaml.
#
# On exhaustion this exits non-zero with the cause NAMED. A refused fetch must stay loud
# and say what it is: without the cause, a network refusal looks like a lint verdict and a
# reader can't tell that the branch is fine.
set -euo pipefail

readonly MAX_ATTEMPTS=4
delay=15

for attempt in $(seq 1 "$MAX_ATTEMPTS"); do
  if uv run prek install-hooks "$@"; then
    exit 0
  fi
  if [ "$attempt" -lt "$MAX_ATTEMPTS" ]; then
    echo "prek hook fetch failed (attempt ${attempt}/${MAX_ATTEMPTS}); retrying in ${delay}s" >&2
    sleep "$delay"
    delay=$((delay * 2))
  fi
done

cat >&2 <<EOF

HOOK FETCH REFUSED, NOT A LINT RESULT.

prek could not clone its hook repositories after ${MAX_ATTEMPTS} attempts, so no hook has
run and nothing has been said about this branch's code. The usual cause is github.com
throttling anonymous downloads from the shared runner address. Re-run the
job: the prek lane UPLOADS the store, and each attempt keeps whatever it managed to clone,
so repeated runs converge.
EOF
exit 1
