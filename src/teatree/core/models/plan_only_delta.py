"""Whether a later commit differs from an earlier one only by the test plans that document a run."""

from teatree.utils import git
from teatree.utils.run import CommandFailedError

PLAN_DIR_NAME = "test-plans"


def only_test_plans_changed(repo: str, earlier: str, later: str, *, untouched_counts: bool = True) -> bool:
    """True iff *earlier* is an ancestor of *later* and every path touched between them is under ``test-plans/``.

    Both the per-commit file lists and the net tree difference are read, without rename detection, so a source change
    reverted in between, a merge resolution and a source file moved under ``test-plans/`` all count as changes. Local
    git only: any failure, a commit this repo does not hold included, answers False. With *untouched_counts* False a
    range that touches no path at all answers False too.
    """
    try:
        if not git.check(repo=repo, args=["merge-base", "--is-ancestor", earlier, later]):
            return False
        listings = (
            git.run_strict_verbatim(
                repo=repo, args=["log", "--no-renames", "--format=", "--name-only", "-z", f"{earlier}..{later}"]
            ),
            git.run_strict_verbatim(repo=repo, args=["diff", "--no-renames", "--name-only", "-z", earlier, later]),
        )
    except (CommandFailedError, OSError):
        return False
    paths = {path for listing in listings for path in listing.split("\0") if path}
    return (untouched_counts or bool(paths)) and all(path.startswith(f"{PLAN_DIR_NAME}/") for path in paths)
