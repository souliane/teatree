"""The local-clone lineage reader decides patch identity and merge replay from real git history."""

from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest

from teatree.core.merge.git_lineage import (
    HeadCommits,
    LineageUnreadableError,
    local_commits,
    local_diff,
    patch_id,
    read_lineage,
)
from teatree.core.merge.head_carry_over import PatchLineage
from teatree.loop.scanners.head_lineage import LocalLineageReader, head_is_carried
from tests._git_repo import make_git_repo, run_git

SLUG = "souliane/teatree"
PR_ID = 5341
_LINES = [f"line {n}" for n in range(1, 21)]


def _write(repo: Path, name: str, lines: list[str]) -> None:
    (repo / name).write_text("\n".join(lines) + "\n")


def _commit(repo: Path, message: str) -> str:
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message)
    return run_git(repo, "rev-parse", "HEAD")


def _edit(repo: Path, name: str, line_number: int, text: str) -> None:
    lines = (repo / name).read_text().splitlines()
    lines[line_number - 1] = text
    _write(repo, name, lines)


def _local_reader(clone: Path | None) -> LocalLineageReader:
    return LocalLineageReader(target_of=lambda _slug, _pr_id: "main", repo=clone)


def _gitlab_read(scenario: "_Scenario", clone: Path | None, new: str, *, old: str = "") -> PatchLineage | None:
    return _local_reader(clone)(slug=SLUG, pr_id=PR_ID, host_kind="gitlab", old_head=old or scenario.old, new_head=new)


@dataclass(slots=True)
class _Scenario:
    repo: Path
    old: str
    clone_parent: Path

    def read(self, new: str) -> PatchLineage | None:
        clone = self.clone_parent / "clone"
        if not clone.exists():
            run_git(self.clone_parent, "clone", "-q", str(self.repo), str(clone))
        return _gitlab_read(self, clone, new)


@pytest.fixture
def scenario(tmp_path: Path) -> _Scenario:
    repo = make_git_repo(tmp_path / "repo")
    _write(repo, "a.txt", _LINES)
    _write(repo, "b.txt", _LINES)
    _commit(repo, "base")
    run_git(repo, "checkout", "-q", "-b", "pr")
    _edit(repo, "a.txt", 2, "pr edit")
    old = _commit(repo, "pr change")
    run_git(repo, "checkout", "-q", "main")
    return _Scenario(repo=repo, old=old, clone_parent=tmp_path)


def _main_edits(scenario: _Scenario, name: str, line_number: int) -> None:
    run_git(scenario.repo, "checkout", "-q", "main")
    _edit(scenario.repo, name, line_number, f"main edit of {name}")
    _commit(scenario.repo, "main moves")


def _merge_main_into_pr(scenario: _Scenario) -> str:
    run_git(scenario.repo, "checkout", "-q", "pr")
    run_git(scenario.repo, "merge", "-q", "--no-edit", "main")
    return run_git(scenario.repo, "rev-parse", "HEAD")


def _clone_of(scenario: _Scenario, tmp_path: Path, *, branch: str = "") -> Path:
    clone = tmp_path / "clone"
    flags = ["--single-branch", "--branch", branch] if branch else []
    run_git(tmp_path, "clone", "-q", *flags, str(scenario.repo), str(clone))
    return clone


class TestPatchIdentity:
    def test_an_empty_diff_has_no_patch_identity(self) -> None:
        assert patch_id("") == ""

    def test_a_manual_merge_cannot_relocate_a_reviewed_hunk_between_identical_blocks(self, tmp_path: Path) -> None:
        repo = make_git_repo(tmp_path / "repo")
        block = ["same"] * 7
        _write(repo, "a.txt", block + ["separator"] * 10 + block)
        _commit(repo, "base")
        run_git(repo, "checkout", "-q", "-b", "pr")
        _edit(repo, "a.txt", 4, "danger()")
        old = _commit(repo, "reviewed patch")
        run_git(repo, "checkout", "-q", "main")
        _write(repo, "b.txt", ["new main"])
        _commit(repo, "main update")
        run_git(repo, "checkout", "-q", "pr")
        run_git(repo, "merge", "--no-commit", "--no-ff", "main")
        _edit(repo, "a.txt", 4, "same")
        _edit(repo, "a.txt", 21, "danger()")
        new = _commit(repo, "manual merge")

        lineage = _Scenario(repo, old, tmp_path).read(new)

        assert lineage is not None
        assert lineage.identical
        assert lineage.refusal_reason == "merge_tree_differs"

    @pytest.mark.parametrize("edit", ["    pr edit", "pr edit  "])
    def test_whitespace_in_a_reviewed_hunk_changes_its_patch_id(self, scenario: _Scenario, edit: str) -> None:
        _main_edits(scenario, "b.txt", 10)
        run_git(scenario.repo, "checkout", "-q", "pr")
        run_git(scenario.repo, "merge", "--no-commit", "--no-ff", "main")
        _edit(scenario.repo, "a.txt", 2, edit)
        new = _commit(scenario.repo, "manual whitespace change")

        lineage = scenario.read(new)

        assert lineage is not None
        assert lineage.old_patch_id != lineage.new_patch_id
        assert lineage.refusal_reason

    @pytest.mark.parametrize("change", ["mode", "rename", "symlink"])
    def test_a_manual_merge_that_changes_file_identity_is_refused(self, scenario: _Scenario, change: str) -> None:
        _main_edits(scenario, "b.txt", 10)
        run_git(scenario.repo, "checkout", "-q", "pr")
        run_git(scenario.repo, "merge", "--no-commit", "--no-ff", "main")
        source = scenario.repo / "a.txt"
        if change == "mode":
            source.chmod(0o755)
        elif change == "rename":
            source.rename(scenario.repo / "renamed.txt")
        else:
            source.unlink()
            source.symlink_to("b.txt")
        new = _commit(scenario.repo, f"manual {change} change")

        lineage = scenario.read(new)

        assert lineage is not None
        assert lineage.refusal_reason

    def test_main_editing_text_next_to_a_hunk_of_a_file_the_pr_changes_differs(self, scenario: _Scenario) -> None:
        _main_edits(scenario, "a.txt", 5)
        new = _merge_main_into_pr(scenario)

        lineage = scenario.read(new)

        assert lineage is not None
        assert lineage.descends
        assert lineage.added_all_merges
        assert not lineage.identical
        assert lineage.refusal_reason == "patch_differs"

    def test_a_fix_commit_on_top_of_the_merge_is_not_a_carry(self, scenario: _Scenario) -> None:
        _main_edits(scenario, "b.txt", 10)
        _merge_main_into_pr(scenario)
        _edit(scenario.repo, "a.txt", 12, "second pr edit")
        new = _commit(scenario.repo, "pr fix")

        lineage = scenario.read(new)

        assert lineage is not None
        assert not lineage.added_all_merges
        assert not lineage.identical
        assert lineage.refusal_reason == "added_commits_not_merges"

    def test_a_non_merge_commit_that_nets_to_nothing_is_still_not_a_merge(self, scenario: _Scenario) -> None:
        run_git(scenario.repo, "checkout", "-q", "pr")
        _edit(scenario.repo, "b.txt", 4, "temporary")
        _commit(scenario.repo, "add")
        run_git(scenario.repo, "revert", "--no-edit", "HEAD")
        new = run_git(scenario.repo, "rev-parse", "HEAD")

        lineage = scenario.read(new)

        assert lineage is not None
        assert lineage.refusal_reason == "added_commits_not_merges"

    def test_a_binary_change_is_refused_because_its_patch_id_ignores_the_bytes(self, scenario: _Scenario) -> None:
        run_git(scenario.repo, "checkout", "-q", "pr")
        (scenario.repo / "blob.bin").write_bytes(b"\x00\x01\x02")
        old = _commit(scenario.repo, "binary")
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)

        lineage = _Scenario(scenario.repo, old, scenario.clone_parent).read(new)

        assert lineage is not None
        assert lineage.refusal == "diff_unavailable"


class TestLocalLineageReader:
    @pytest.mark.parametrize("clone_available", [False, True])
    def test_patch_identity_cannot_replace_an_unavailable_merge_replay(
        self, scenario: _Scenario, tmp_path: Path, *, clone_available: bool
    ) -> None:
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)
        old_commits = HeadCommits(scenario.old, local_commits(scenario.repo, "main", scenario.old))
        new_commits = HeadCommits(new, local_commits(scenario.repo, "main", new))
        replay_clone = make_git_repo(tmp_path / "missing-head") if clone_available else None

        refused = read_lineage(
            old=old_commits,
            new=new_commits,
            diff_of=lambda head: local_diff(scenario.repo, "main", head),
            repo=replay_clone,
        )

        assert refused.old_patch_id
        assert refused.old_patch_id == refused.new_patch_id
        assert refused.refusal_reason == "merge_tree_unavailable"
        control = read_lineage(
            old=old_commits,
            new=new_commits,
            diff_of=lambda head: local_diff(scenario.repo, "main", head),
            repo=scenario.repo,
        )
        assert control.identical
        assert control.refusal_reason == ""

    def test_an_unreadable_patch_id_does_not_carry_the_review(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path)
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)
        refused = CompletedProcess(["git", "patch-id", "--verbatim"], 2, "", "patch reader unavailable")

        with patch("teatree.core.merge.git_lineage.run_allowed_to_fail", return_value=refused):
            assert _gitlab_read(scenario, clone, new) is None

        control = _gitlab_read(scenario, clone, new)
        assert control is not None
        assert control.identical
        assert control.refusal_reason == ""

    def test_a_pure_merge_of_main_carries_an_identical_patch(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path)
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)

        lineage = _gitlab_read(scenario, clone, new)

        assert lineage is not None
        assert (lineage.descends, lineage.added_all_merges, lineage.refusal) == (True, True, "")
        assert lineage.old_patch_id
        assert lineage.identical
        assert lineage.refusal_reason == ""

    def test_a_non_merge_commit_added_is_refused(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path)
        run_git(scenario.repo, "checkout", "-q", "pr")
        _edit(scenario.repo, "a.txt", 12, "second pr edit")
        new = _commit(scenario.repo, "pr fix")

        lineage = _gitlab_read(scenario, clone, new)

        assert lineage is not None
        assert lineage.refusal_reason == "added_commits_not_merges"

    def test_an_unrelated_force_pushed_head_does_not_descend(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path)
        run_git(scenario.repo, "checkout", "-q", "pr")
        run_git(scenario.repo, "commit", "-q", "--amend", "-m", "reworded")
        new = run_git(scenario.repo, "rev-parse", "HEAD")

        lineage = _gitlab_read(scenario, clone, new)

        assert lineage is not None
        assert lineage.refusal_reason == "not_descendant"

    def test_a_merge_with_a_hand_edit_is_refused(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path)
        _main_edits(scenario, "b.txt", 10)
        run_git(scenario.repo, "checkout", "-q", "pr")
        run_git(scenario.repo, "merge", "--no-commit", "--no-ff", "main")
        _edit(scenario.repo, "b.txt", 3, "hand edit")
        new = _commit(scenario.repo, "manual merge")

        lineage = _gitlab_read(scenario, clone, new)

        assert lineage is not None
        assert lineage.refusal_reason == "merge_tree_differs"

    def test_a_missing_clone_cannot_prove_the_merge(self, scenario: _Scenario, tmp_path: Path) -> None:
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)

        lineage = _gitlab_read(scenario, tmp_path / "missing", new)

        assert lineage is not None
        assert lineage.refusal_reason == "merge_tree_unavailable"

    def test_a_repository_with_no_local_clone_cannot_prove_the_merge(self, scenario: _Scenario) -> None:
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)

        with patch("teatree.loop.scanners.head_lineage.matching_clone", return_value=None):
            lineage = _gitlab_read(scenario, None, new)

        assert lineage is not None
        assert lineage.refusal_reason == "merge_tree_unavailable"

    def test_a_clone_with_neither_head_fetches_them(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path, branch="main")
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)

        lineage = _gitlab_read(scenario, clone, new)

        assert lineage is not None
        assert lineage.refusal_reason == ""

    def test_an_old_head_nobody_serves_is_retried_not_judged(self, scenario: _Scenario, tmp_path: Path) -> None:
        clone = _clone_of(scenario, tmp_path)
        _main_edits(scenario, "b.txt", 10)
        new = _merge_main_into_pr(scenario)

        assert _gitlab_read(scenario, clone, new, old="f" * 40) is None

    def test_a_target_branch_the_forge_would_not_name_is_retried_not_judged(
        self, scenario: _Scenario, tmp_path: Path
    ) -> None:
        clone = _clone_of(scenario, tmp_path)

        def unreadable(_slug: str, _pr_id: int) -> str:
            raise LineageUnreadableError

        reader = LocalLineageReader(target_of=unreadable, repo=clone)

        assert reader(slug=SLUG, pr_id=PR_ID, host_kind="gitlab", old_head=scenario.old, new_head=scenario.old) is None


def test_a_carry_exception_leaves_the_head_unreviewed() -> None:
    with patch("teatree.loop.scanners.head_lineage.carry_over_head", side_effect=RuntimeError("probe failed")):
        assert not head_is_carried(
            slug=SLUG,
            pr_id=PR_ID,
            head_sha="a" * 40,
            host_kind="gitlab",
            reader=LocalLineageReader(),
        )
