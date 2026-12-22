import argparse
import sys
from pathlib import Path

from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db import DatabaseError

from teatree.docs_refresh_batch import DocsRefreshBatch
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX
from teatree.utils import git
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.run import CommandFailedError
from teatree.utils.work_tree import WorkTreeError


def batch_for_checkout(root: Path) -> DocsRefreshBatch:
    ensure_django()
    from teatree.core.worktree.docs_refresh_publication import batch_for_checkout as load_batch

    return load_batch(root)


def check_checkout(root: Path, batch: object) -> list[str]:
    from teatree.core.worktree.docs_refresh_scope import check_checkout as validate_checkout

    return validate_checkout(root, batch)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    root = parser.parse_args(argv).root
    if not git.current_branch(repo=str(root)).startswith(DOCS_REFRESH_BRANCH_PREFIX):
        return 0
    try:
        findings = check_checkout(root, batch_for_checkout(root))
    except (
        OSError,
        ValueError,
        TypeError,
        ObjectDoesNotExist,
        MultipleObjectsReturned,
        DatabaseError,
        CommandFailedError,
        WorkTreeError,
    ) as exc:
        print(f"Documentation refresh held: {exc}", file=sys.stderr)
        return 1
    for finding in findings:
        print(finding)
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
