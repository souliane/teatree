"""Fail when the CLI reference page drifts from the ``t3`` command tree.

The page is read from the git index, the bytes the commit records, so an unstaged regeneration cannot hide a stale
committed page. The fix is to run ``generate_cli_reference.py`` and stage the result.
"""

from generate_cli_reference import DEFAULT_OUTPUT, REPO_ROOT, render
from generated_doc_staging import staged_or_working_text


def main() -> int:
    if render() == staged_or_working_text(REPO_ROOT, DEFAULT_OUTPUT.relative_to(REPO_ROOT).as_posix()):
        return 0
    print("The CLI reference page is out of sync with the t3 command tree. Regenerate and stage it:")
    print("  uv run python scripts/hooks/generate_cli_reference.py")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
