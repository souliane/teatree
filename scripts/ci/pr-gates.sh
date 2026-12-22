#!/usr/bin/env bash
# A pull request's own gates: first the gates that compare two refs, then the
# --cached gates over the pull request's diff staged on its merge base (a clean checkout stages nothing).
set -euo pipefail
: "${BASE_REF:?the base branch of the pull request}" "${HEAD_REF:?the branch of the pull request}"

base="origin/$BASE_REF"

uv run python scripts/ci/loc_ratchet.py "$base" HEAD
uv run python scripts/hooks/check_module_health.py --from-ref "$base"
if git diff --name-only "$base...HEAD" | grep -qx 'docs/BLUEPRINT.md'; then
  uv run python scripts/hooks/check_blueprint_invariant_numbering.py --ci --base-ref="$base"
fi

merge_base=$(git merge-base "$base" HEAD)
git reset --soft "$merge_base"
if git diff --cached --quiet; then
  echo "pr-gates: the tree equals ${merge_base}, so the staged-diff gates would pass on no input; refusing." >&2
  exit 1
fi
echo "staged $(git diff --cached --name-only | wc -l) files of the pull request against ${merge_base}"

# The staged lock may differ from the working pyproject, and a read-only gate must not re-lock.
export UV_FROZEN=1
uv run prek run gate-relaxation --config .pre-commit-config.yaml
uv run prek run no-silent-skip --config .pre-commit-config.yaml
uv run prek run skill-prose-ban --config .pre-commit-config.yaml
uv run python scripts/hooks/check_doc_update.py
uv run python scripts/hooks/check_e2e_no_skip.py
uv run python scripts/hooks/check_comment_density.py
