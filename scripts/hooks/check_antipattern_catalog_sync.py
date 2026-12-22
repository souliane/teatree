"""Fail when ``antipatterns.yaml`` drifts from its generated page.

Both inputs are read from the git index, the bytes the commit records, so an unstaged regeneration cannot hide a
stale committed page. The fix is to run ``generate_antipattern_catalog.py`` and stage the result.
"""

from pathlib import Path

from generate_antipattern_catalog import build_markdown
from generated_doc_staging import staged_or_working_text

_REPO_ROOT = Path(__file__).resolve().parents[2]
_YAML_REL = "src/teatree/quality/antipatterns.yaml"
_DOC_REL = "docs/generated/antipattern-catalog.md"


def check(repo_root: Path) -> int:
    expected = build_markdown(staged_or_working_text(repo_root, _YAML_REL))
    if expected == staged_or_working_text(repo_root, _DOC_REL):
        return 0
    print("Anti-pattern catalog doc is out of sync with antipatterns.yaml. Regenerate and stage it:")
    print("  uv run python scripts/hooks/generate_antipattern_catalog.py")
    return 1


def main() -> int:
    return check(_REPO_ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
