"""Pre-cold-review / pre-ship branch-currency conflict gate.

The gate fetches the target and predicts conflicts without changing the
reviewed head or worktree. Real Git repositories under ``tmp_path`` cover
a clean stale branch, a conflicting branch, and an already-current branch.
"""

import socket
import subprocess
import time
from pathlib import Path

import pytest

from teatree.core.worktree import branch_currency as branch_currency_module
from teatree.core.worktree.branch_currency import (
    BranchStaleness,
    MergeConflict,
    branch_behind_target,
    fetch_target_head,
    require_current_branch,
    sha_conflicts_with_target,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_remote(tmp_path: Path) -> Path:
    """Create a bare remote with one commit on ``main`` containing ``a.txt``."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(seed, "config", "user.name", "Tester")
    (seed / "a.txt").write_text("base\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-m", "initial")

    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))
    return bare


def _clone(tmp_path: Path, bare: Path, name: str = "clone") -> Path:
    clone = tmp_path / name
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(clone, "config", "user.name", "Tester")
    return clone


def _advance_remote(tmp_path: Path, bare: Path, *, filename: str, content: str) -> None:
    """Add a new file (no overlap with feature work) on the remote's main."""
    work = tmp_path / f"advance-{filename}"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(work, "config", "user.name", "Tester")
    (work / filename).write_text(content)
    _git(work, "add", filename)
    _git(work, "commit", "-m", f"remote: add {filename}")
    _git(work, "push", "origin", "main")


def _advance_remote_overlap(tmp_path: Path, bare: Path) -> None:
    """Advance the remote with a change to ``a.txt`` that will conflict."""
    work = tmp_path / "advance-overlap"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(work, "config", "user.name", "Tester")
    (work / "a.txt").write_text("remote-change\n")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-m", "remote: change a.txt")
    _git(work, "push", "origin", "main")


def _make_feature_branch(clone: Path, branch: str, filename: str, content: str) -> None:
    _git(clone, "checkout", "-b", branch)
    (clone / filename).write_text(content)
    _git(clone, "add", filename)
    _git(clone, "commit", "-m", f"feature: {filename}")


def _make_overlap_branch(clone: Path, branch: str) -> None:
    """Feature branch that touches ``a.txt`` (will conflict with remote-overlap)."""
    _git(clone, "checkout", "-b", branch)
    (clone / "a.txt").write_text("feature-change\n")
    _git(clone, "add", "a.txt")
    _git(clone, "commit", "-m", "feature: change a.txt")


def _resolve_and_push_from_a_second_clone(tmp_path: Path, bare: Path, branch: str) -> None:
    """Simulate another session pushing a conflict-resolving merge.

    ``stale_clone``'s local ``refs/heads/<branch>`` is left exactly where it
    was before this runs — only ``origin/<branch>`` on the bare remote
    advances. This reproduces a worktree whose local branch ref predates work
    another checkout already pushed.
    """
    second = tmp_path / "second-clone"
    _git(tmp_path, "clone", str(bare), str(second))
    _git(second, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(second, "config", "user.name", "Tester")
    _git(second, "checkout", branch)
    _git(second, "merge", "origin/main", "-X", "ours", "-m", "merge: resolve conflict with main")
    _git(second, "push", "origin", branch)


class TestBranchBehindTarget:
    def test_returns_none_when_branch_already_current(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        # No remote advance — branch is current with origin/main.
        result = branch_behind_target(str(clone), "feat/x")
        assert result is None

    def test_returns_staleness_when_target_advanced(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")

        result = branch_behind_target(str(clone), "feat/x")

        assert isinstance(result, BranchStaleness)
        assert result.branch == "feat/x"
        assert result.target == "origin/main"
        assert result.behind_count == 1

    def test_uses_the_pushed_remote_tip_when_the_local_ref_is_stale(self, tmp_path: Path) -> None:
        """``git fetch`` refreshes ``origin/<branch>``, never the local ref.

        A worktree whose local ``refs/heads/<branch>`` predates a push made
        from another checkout must judge currency by the pushed tip, not by
        stale local state nobody will ever open a PR from. Here the pushed
        tip has already merged ``origin/main``, so it is current — the
        stale local ref (pre-merge) has not, so the unfixed code reports it
        as behind.
        """
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        _git(clone, "push", "-u", "origin", "feat/x")
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")
        # Another checkout merges main's advance into feat/x and pushes —
        # `clone`'s own refs/heads/feat/x stays at the pre-merge commit.
        second = tmp_path / "second-clone"
        _git(tmp_path, "clone", str(bare), str(second))
        _git(second, "config", "user.email", "t@e.st")  # privacy-scan:allow
        _git(second, "config", "user.name", "Tester")
        _git(second, "checkout", "feat/x")
        _git(second, "merge", "origin/main", "-m", "merge: catch up with main")
        _git(second, "push", "origin", "feat/x")

        result = branch_behind_target(str(clone), "feat/x")

        assert result is None


class TestRequireCurrentBranch:
    def test_refuses_wrong_checkout_when_branch_is_current(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        _git(clone, "checkout", "-b", "other")
        before = _git(clone, "rev-parse", "HEAD")

        result = require_current_branch(str(clone), "feat/x")

        assert result["error"] is not None
        assert "is on 'other', not recorded branch 'feat/x'" in result["error"]
        assert _git(clone, "rev-parse", "HEAD") == before

    def test_accepts_branch_that_shares_its_name_with_a_tag(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "v2", "b.txt", "feature\n")
        _git(clone, "tag", "v2", "HEAD~1")
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")

        pre_merge_sha = _git(clone, "rev-parse", "refs/heads/v2")
        staleness = branch_behind_target(str(clone), "v2")
        result = require_current_branch(str(clone), "v2")

        assert staleness is not None
        assert staleness.base_oid == pre_merge_sha
        assert result["error"] is None
        assert _git(clone, "rev-parse", "HEAD") == pre_merge_sha

    def test_refuses_to_merge_into_another_checked_out_branch(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        _git(clone, "checkout", "-b", "other")
        (clone / "d.txt").write_text("other\n")
        _git(clone, "add", "d.txt")
        _git(clone, "commit", "-m", "other")
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")
        before = _git(clone, "rev-parse", "HEAD")

        result = require_current_branch(str(clone), "feat/x")

        assert "is on 'other', not recorded branch 'feat/x'" in (result["error"] or "")
        assert _git(clone, "rev-parse", "HEAD") == before

    def test_refuses_to_merge_at_detached_head(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        before = _git(clone, "rev-parse", "HEAD")
        _git(clone, "checkout", "--detach", before)
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")

        result = require_current_branch(str(clone), "feat/x")

        assert "detached HEAD" in (result["error"] or "")
        assert _git(clone, "rev-parse", "HEAD") == before

    def test_clean_behind_branch_keeps_its_reviewed_head(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")

        before = _git(clone, "rev-parse", "HEAD")
        result = require_current_branch(str(clone), "feat/x", target="origin/main")

        assert isinstance(result, dict)
        assert result["error"] is None
        assert _git(clone, "rev-parse", "HEAD") == before
        assert _git(clone, "status", "--porcelain") == ""

    def test_stale_local_ref_does_not_report_a_conflict_the_pushed_tip_already_resolved(self, tmp_path: Path) -> None:
        """A checkout's local branch ref can predate a push made elsewhere.

        ``clone`` is checked out on ``feat/x`` the whole time (so the
        checkout-identity check passes) but its local ``refs/heads/feat/x``
        still points at the pre-resolution commit. The real, pushed
        ``origin/feat/x`` already merges clean with ``origin/main`` — the
        gate must judge currency by that pushed tip, not the stale local one.
        """
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_overlap_branch(clone, "feat/x")
        _git(clone, "push", "-u", "origin", "feat/x")
        _advance_remote_overlap(tmp_path, bare)
        _resolve_and_push_from_a_second_clone(tmp_path, bare, "feat/x")

        result = require_current_branch(str(clone), "feat/x", target="origin/main")

        assert result["error"] is None, result["error"]

    def test_refuses_on_conflict_with_actionable_hint(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_overlap_branch(clone, "feat/x")
        _advance_remote_overlap(tmp_path, bare)

        result = require_current_branch(str(clone), "feat/x", target="origin/main")

        error = result["error"]
        assert error is not None
        assert "conflict" in error.lower()
        assert error == "refusing to ship: merging origin/main into 'feat/x' would conflict in: a.txt."
        # Hint must mention manual resolution path.
        hint = result["hint"]
        assert hint is not None
        assert "git merge" in hint

    def test_already_current_noop_returns_unchanged_sha(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        pre_sha = _git(clone, "rev-parse", "HEAD")

        result = require_current_branch(str(clone), "feat/x", target="origin/main")

        assert result["error"] is None
        assert _git(clone, "rev-parse", "HEAD") == pre_sha

    def test_dry_run_does_not_merge(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")
        pre_sha = _git(clone, "rev-parse", "HEAD")

        result = require_current_branch(str(clone), "feat/x", target="origin/main", dry_run=True)

        # No merge ran — HEAD unchanged.
        assert _git(clone, "rev-parse", "HEAD") == pre_sha
        assert result["hint"] is not None


class TestShaConflictsWithTarget:
    """Conflict-only CLEAR gate: behind alone is fine; only conflicts block."""

    def test_returns_none_when_already_current(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        # No remote advance — nothing behind, nothing to conflict.
        assert sha_conflicts_with_target(str(clone), "feat/x") is None

    def test_returns_none_when_behind_but_mergeable(self, tmp_path: Path) -> None:
        """The core requirement: a behind-but-conflict-free SHA is NOT blocked."""
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")
        # Target advances with a non-overlapping file — clean merge.
        _advance_remote(tmp_path, bare, filename="c.txt", content="remote-add\n")
        feature_sha = _git(clone, "rev-parse", "feat/x")

        # Confirm it really is behind (the old gate would have blocked here).
        assert branch_behind_target(str(clone), "feat/x") is not None
        # The conflict-only gate lets it through.
        assert sha_conflicts_with_target(str(clone), feature_sha) is None

    def test_returns_conflict_when_behind_and_overlapping(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_overlap_branch(clone, "feat/x")
        _advance_remote_overlap(tmp_path, bare)
        feature_sha = _git(clone, "rev-parse", "feat/x")

        result = sha_conflicts_with_target(str(clone), feature_sha)

        assert isinstance(result, MergeConflict)
        assert result.behind_count == 1
        assert "a.txt" in result.conflicting_paths

    def test_does_not_mutate_worktree(self, tmp_path: Path) -> None:
        """merge-tree prediction never touches HEAD or the working tree."""
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_overlap_branch(clone, "feat/x")
        _advance_remote_overlap(tmp_path, bare)
        pre_sha = _git(clone, "rev-parse", "HEAD")

        sha_conflicts_with_target(str(clone), "feat/x")

        assert _git(clone, "rev-parse", "HEAD") == pre_sha
        assert _git(clone, "status", "--porcelain") == ""

    def test_fetch_failure_is_inconclusive_skip(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_overlap_branch(clone, "feat/x")
        _advance_remote_overlap(tmp_path, bare)
        monkeypatch.setattr(branch_currency_module, "_fetch_target", lambda repo, target: False)

        assert sha_conflicts_with_target(str(clone), "feat/x") is None


class TestFetchFailureSurface:
    def test_fetch_failure_surfaces_as_inconclusive_skip(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed fetch must not block — same posture as clone_guard."""
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _make_feature_branch(clone, "feat/x", "b.txt", "feature\n")

        monkeypatch.setattr(branch_currency_module, "_fetch_target", lambda repo, target: False)

        result = require_current_branch(str(clone), "feat/x", target="origin/main")

        # Inconclusive — no error block, no merge.
        assert result["error"] is None


class TestFetchTargetHead:
    def test_returns_the_live_remote_head(self, tmp_path: Path) -> None:
        bare = _make_remote(tmp_path)
        clone = _clone(tmp_path, bare)
        _advance_remote(tmp_path, bare, filename="b.txt", content="later\n")

        assert fetch_target_head(str(clone), "origin/main") == _git(bare, "rev-parse", "main")

    def test_a_failing_fetch_means_could_not_tell(self, tmp_path: Path) -> None:
        clone = _clone(tmp_path, _make_remote(tmp_path))
        _git(clone, "remote", "set-url", "origin", str(tmp_path / "no-such-remote.git"))

        assert fetch_target_head(str(clone), "origin/main") == ""

    def test_a_remote_that_never_answers_means_could_not_tell_after_the_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = _clone(tmp_path, _make_remote(tmp_path))
        monkeypatch.setattr(branch_currency_module, "PLAN_CURRENCY_FETCH_TIMEOUT_SECONDS", 0.5)
        with socket.socket() as silent_remote:
            silent_remote.bind(("127.0.0.1", 0))
            silent_remote.listen(1)
            _git(clone, "remote", "set-url", "origin", f"http://127.0.0.1:{silent_remote.getsockname()[1]}/repo.git")

            started = time.monotonic()
            head = fetch_target_head(str(clone), "origin/main")

        assert head == ""
        assert time.monotonic() - started < 10
