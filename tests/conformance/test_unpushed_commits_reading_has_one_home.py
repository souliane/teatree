"""Whether a ref holds commits no remote has is read by one helper; the listed older readings may only go away."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "utils/git_worktree.py"
_OLDER_READINGS = {
    "core/work_disposition/evidence.py": "counts them beside the branch's other publication facts, in one probe",
    "cli/doctor/checks_worktree_health.py": "a read-only doctor listing that never raises",
    "core/forge_push_refs.py": "asks a wider question: a commit no branch, tag or remote holds",
}


def _reads_commits_no_remote_holds(tree: ast.Module) -> bool:
    lists = (node for node in ast.walk(tree) if isinstance(node, ast.List))
    return any(
        {"--not", "--remotes"} <= {item.value for item in found.elts if isinstance(item, ast.Constant)}
        for found in lists
    )


def test_the_reading_lives_in_its_home_and_the_listed_older_sites() -> None:
    sites = {
        path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _reads_commits_no_remote_holds(tree)
    }

    assert sites == {_HOME, *_OLDER_READINGS}


def test_a_planted_reading_is_seen() -> None:
    assert _reads_commits_no_remote_holds(ast.parse('run(args=["rev-list", "--count", "HEAD", "--not", "--remotes"])'))
    assert not _reads_commits_no_remote_holds(ast.parse('run(args=["rev-list", "--count", "HEAD"])'))
