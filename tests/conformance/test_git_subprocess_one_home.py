"""A git runner or default-branch probe lives in ``teatree.utils.git``; a private copy elsewhere may only be removed.

The allow-list below is the debt the tree already carries. A module-level ``_git`` or ``_default_branch`` that is
not on it fails the scan, and an entry whose function is gone fails it too, so the list can only shrink.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED_ROOTS = ("src/teatree", "hooks/scripts", "scripts")
HOME_PREFIX = "src/teatree/utils/"
PRIVATE_NAMES = frozenset({"_git", "_default_branch"})

PRIVATE_COPIES = frozenset(
    {
        "src/teatree/agents/coordinator_limit_rules.py:_git",
        "src/teatree/core/fleet/claim.py:_git",
        "src/teatree/core/gates/clone_guard.py:_git",
        "src/teatree/core/gates/git_hooks_preflight.py:_git",
        "src/teatree/core/gates/main_clone_env.py:_default_branch",
        "src/teatree/core/merge/head_guard.py:_git",
        "src/teatree/core/merge/head_overlap.py:_git",
        "src/teatree/core/migration_leaf_probe.py:_git",
        "src/teatree/core/stop_snapshot.py:_git",
        "src/teatree/core/worktree/branch_currency.py:_git",
        "src/teatree/hooks/bot_push_gate.py:_git",
        "src/teatree/hooks/commit_objects.py:_git",
        "src/teatree/hooks/remote_holds.py:_git",
        "src/teatree/loop/scanners/pull_main_clone.py:_git",
        "src/teatree/session_guard/destination_proof.py:_git",
        "src/teatree/merge_gates/resurrected_tests.py:_git",
        "src/teatree/quality/changed_set.py:_git",
        "src/teatree/quality/hand_written_loc.py:_git",
        "hooks/scripts/foreign_branch_push_gate.py:_git",
        "hooks/scripts/session_end_work_check.py:_git",
        "scripts/ci/deploy_init_skill_source.py:_git",
    }
)


def _private_copies(root: Path, scanned: tuple[str, ...] = SCANNED_ROOTS) -> set[str]:
    found = set()
    for scanned_root in scanned:
        for path in python_files(root / scanned_root):
            relative = path.relative_to(root).as_posix()
            if relative.startswith(HOME_PREFIX):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found.update(
                f"{relative}:{node.name}"
                for node in tree.body
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in PRIVATE_NAMES
            )
    return found


def test_no_new_private_git_runner_or_default_branch_probe() -> None:
    assert sorted(_private_copies(REPO_ROOT) - PRIVATE_COPIES) == []


def test_every_allowed_copy_still_exists() -> None:
    assert sorted(PRIVATE_COPIES - _private_copies(REPO_ROOT)) == []


def test_the_scan_sees_a_planted_copy_and_skips_the_home(tmp_path: Path) -> None:
    (tmp_path / "src" / "teatree" / "utils").mkdir(parents=True)
    (tmp_path / "src" / "teatree" / "cli").mkdir(parents=True)
    (tmp_path / "src" / "teatree" / "utils" / "git_run.py").write_text("def _git():\n    return ''\n", encoding="utf-8")
    (tmp_path / "src" / "teatree" / "cli" / "planted.py").write_text(
        "def _default_branch(repo):\n    return 'main'\n\n\nclass C:\n    def _git(self):\n        return ''\n",
        encoding="utf-8",
    )

    assert _private_copies(tmp_path, scanned=("src/teatree",)) == {"src/teatree/cli/planted.py:_default_branch"}
