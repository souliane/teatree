"""Diffs of a checkout are read through one read-only reader that no setting of the checkout can rewrite."""

import ast
import shutil
import subprocess
from pathlib import Path

from teatree.utils.git_run import read_only_diff, run_strict_verbatim

_GIT = shutil.which("git") or "/usr/bin/git"
_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = "utils/git_run.py"
#: Diff calls built by hand before the reader existed; this list only shrinks as they move onto it.
_BUILT_BY_HAND = {
    "agents/coding_result_salvage.py": 1,
    "agents/exhaustion_carryover.py": 1,
    "agents/work_disposition_investigation.py": 1,
    "cli/comment_density_tools.py": 2,
    "cli/django_groups_ops.py": 1,  # the `t3 notion diff` row of the CLI help table, a word and not a git argv
    "cli/enforcement_tools.py": 1,
    "core/cleanup/cleanup.py": 1,
    "core/cleanup/cleanup_salvage.py": 1,
    "core/cleanup/orphan_checkouts.py": 1,
    "core/cleanup/unshipped_work.py": 2,
    "core/cleanup/working_tree_dirt.py": 3,
    "core/merge/git_lineage.py": 1,
    "core/merge/head_overlap.py": 1,
    "core/models/plan_only_delta.py": 1,
    "core/push/fast_push.py": 1,
    "core/review/critic_continuity.py": 2,
    "core/work_disposition/evidence.py": 1,
    "core/worktree/branch_classification.py": 1,
    "core/worktree/branch_landed.py": 1,
    "core/worktree/docs_refresh_scope.py": 1,
    "core/worktree/orphan_emit.py": 1,
    "core/worktree/worktree_emit.py": 1,
    "hooks/portable/check_module_health.py": 5,
    "hooks/portable/check_no_silent_skip.py": 1,
    "hooks/portable/check_pr_body_stray.py": 1,
    "loop/scanners/pull_main_clone.py": 1,
    "cleanup_proof/capture.py": 4,
    "cleanup_proof/working_files.py": 2,
    "forge_writer/rules/push.py": 1,
    "session_guard/git_commands.py": 1,
    "merge_gates/merge_request_review_head.py": 1,
    "mutant_table/change.py": 1,
    "merge_gates/resurrected_tests.py": 1,
    "started_tickets/interrupted_push.py": 1,
    "quality/changed_set.py": 3,
    "quality/diff_base.py": 1,
    "quality/docs_history.py": 1,
    "quality/hand_written_loc.py": 2,
    "quality/mutation_run.py": 1,
    "quality/revert_sweep.py": 3,
    "quality/review_evidence.py": 1,
    "quality/rule_clauses.py": 1,
    "utils/git_branch.py": 1,
    "utils/git_status.py": 1,
    "utils/target_merge.py": 1,
    "utils/work_tree.py": 2,
}


def _hand_built_diffs(tree: ast.AST) -> int:
    found = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.List | ast.Tuple):
            items = node.elts
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") != "get":
            items = node.args
        else:
            continue
        found += sum(isinstance(item, ast.Constant) and item.value == "diff" for item in items)
    return found


def _git(repo: Path, *args: str) -> None:
    subprocess.run([_GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_a_working_tree_diff_reads_no_driver_colour_or_prefix_setting_of_the_checkout(tmp_path: Path) -> None:
    repo, ran = tmp_path / "repo", tmp_path / "ran"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "page.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("*.ts diff=custom\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "page.ts").write_text("export const a = 2;\n", encoding="utf-8")
    driver = tmp_path / "driver.sh"
    driver.write_text(f"#!/bin/sh\ntouch {ran}\necho converted\n", encoding="utf-8")
    driver.chmod(0o755)
    for key, value in (("diff.external", str(driver)), ("diff.custom.textconv", str(driver))):
        _git(repo, "config", key, value)
    _git(repo, "config", "color.diff", "always")
    _git(repo, "config", "diff.noprefix", "true")

    diff = run_strict_verbatim(repo=str(repo), args=read_only_diff("HEAD", "--binary"))

    assert not ran.exists()
    assert "--- a/page.ts\n+++ b/page.ts\n" in diff
    assert "+export const a = 2;\n" in diff
    assert "\x1b[" not in diff


def test_no_new_diff_is_built_by_hand_outside_the_reader() -> None:
    built = {
        relative: count
        for path in sorted(_SRC.rglob("*.py"))
        if (relative := str(path.relative_to(_SRC))) != _HOME
        and (count := _hand_built_diffs(ast.parse(path.read_text(encoding="utf-8"))))
    }

    assert built == _BUILT_BY_HAND


def test_the_ticket_change_readers_build_no_diff_by_hand() -> None:
    readers = ("utils/git_commit.py", "core/worktree/checkout_state.py", "core/evidence/e2e_need_record.py")

    assert {reader: _BUILT_BY_HAND.get(reader, 0) for reader in readers} == dict.fromkeys(readers, 0)
