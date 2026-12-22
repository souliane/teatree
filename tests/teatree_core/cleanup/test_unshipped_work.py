"""Capture of a checkout's unshipped work — real git under ``tmp_path``.

The population these guard is the agent scratch checkout: staged-but-uncommitted
edits, tracked modifications, and commits on no remote. The load-bearing case is
the STAGED-ONLY one — ``git diff`` compares the working tree to the INDEX, so a
checkout whose entire delta is staged reads as 0 bytes of diff while holding real
work. Every assertion here is driven through the production capture, so a probe
that regressed to a bare ``git diff`` reports an empty patch and fails.
"""

import itertools
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.db import ProgrammingError
from django.test import TestCase, TransactionTestCase

from teatree.core.cleanup.unshipped_restore import restore_bundle
from teatree.core.cleanup.unshipped_work import (
    COMMITS_SUFFIX,
    UNCOMMITTED_SUFFIX,
    UNREADABLE_SUFFIX,
    UnshippedWork,
    _commits_patch,
    _record_defaults,
    bundle_path,
    capture_unshipped_work,
    probe_unshipped_work,
    write_salvage_bundle,
)
from teatree.core.models import UnshippedWorkRecord
from teatree.utils import git
from teatree.utils.git_sync import RemoteReadError
from teatree.utils.run import CommandFailedError
from tests._db_failure import database_failure
from tests._scoped_sleep import sleep_recorded
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git


def _git_out(*args: str, cwd: Path) -> str:
    return subprocess.run(
        [_GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=_clean_env()
    ).stdout


def test_commit_patch_keeps_git_argv_bounded(tmp_path: Path) -> None:
    commits = [f"{number:040x} subject" for number in range(300)]
    groups: list[list[str]] = []

    def bounded_git(*, repo: str, args: list[str]) -> str:
        del repo
        shas = [arg for arg in args if len(arg) == 40]
        assert len(shas) <= 128
        groups.append(shas)
        return "".join(f"{sha}\n" for sha in shas)

    with patch("teatree.core.cleanup.unshipped_work.git.run_strict_verbatim", side_effect=bounded_git):
        patch_text = _commits_patch(tmp_path, commits)

    assert len(groups) == 3
    assert patch_text.splitlines() == [line.split()[0] for line in reversed(commits)]


class _CheckoutFixture(TestCase):
    """A clone pushed to a bare origin, plus a worktree the tests dirty."""

    @pytest.fixture(autouse=True)
    def _tmp_checkout(self, tmp_path: Path) -> None:
        self.artifacts = tmp_path / "artifacts"
        self.origin = tmp_path / "origin.git"
        self.origin.mkdir()
        _run_git("init", "-q", "--bare", "-b", "main", cwd=self.origin)
        self.clone = tmp_path / "clone"
        self.clone.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=self.clone)
        _run_git("config", "user.email", "t@t", cwd=self.clone)
        _run_git("config", "user.name", "t", cwd=self.clone)
        _run_git("remote", "add", "origin", str(self.origin), cwd=self.clone)
        (self.clone / "tracked.py").write_text("value = 1\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.clone)
        _run_git("commit", "-q", "-m", "initial", cwd=self.clone)
        _run_git("push", "-q", "-u", "origin", "main", cwd=self.clone)
        self.checkout = tmp_path / "agent-deadbeef"
        _run_git("worktree", "add", "-q", "-b", "feat", str(self.checkout), cwd=self.clone)

    def _stage_only(self) -> None:
        """Stage a tracked modification and leave the working tree matching the index."""
        (self.checkout / "tracked.py").write_text("value = 2\n", encoding="utf-8")
        _run_git("add", "tracked.py", cwd=self.checkout)

    def _commit_locally(self, subject: str) -> str:
        (self.checkout / f"{subject}.py").write_text("x = 1\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.checkout)
        _run_git("commit", "-q", "-m", subject, cwd=self.checkout)
        return _git_out("rev-parse", "HEAD", cwd=self.checkout).strip()


class TestProbeSeesTheIndex(_CheckoutFixture):
    def test_ignored_file_is_listed_and_captured(self) -> None:
        (self.checkout / ".gitignore").write_text("notes.local\n", encoding="utf-8")
        _run_git("add", ".gitignore", cwd=self.checkout)
        _run_git("commit", "-q", "-m", "ignore notes", cwd=self.checkout)
        (self.checkout / "notes.local").write_text("keep this\n", encoding="utf-8")
        assert _git_out("status", "--porcelain", cwd=self.checkout) == ""

        work = probe_unshipped_work(self.checkout)

        assert "notes.local" in work.dirty_paths
        assert "keep this" in work.uncommitted_patch

    def test_large_ignored_file_is_named_without_copying_its_content(self) -> None:
        (self.checkout / ".gitignore").write_text("dump.local\n", encoding="utf-8")
        (self.checkout / "dump.local").write_bytes(b"z" * (8 * 1024 * 1024 + 1))

        work = probe_unshipped_work(self.checkout)

        assert "dump.local" in work.dirty_paths
        assert "zzzzzzzz" not in work.uncommitted_patch
        assert work.unreadable == ""

    def test_aggregate_limit_overflow_stays_out_of_the_patch_and_is_no_read_failure(self) -> None:
        (self.checkout / ".gitignore").write_text("*.local\n", encoding="utf-8")
        (self.checkout / "first.local").write_bytes(b"\0" * (5 * 1024 * 1024))
        (self.checkout / "second.local").write_bytes(b"\0" * (5 * 1024 * 1024))

        work = probe_unshipped_work(self.checkout)

        assert sorted(work.ignored_paths) == ["first.local", "second.local"]
        assert "first.local" in work.uncommitted_patch
        assert "second.local" not in work.uncommitted_patch
        assert work.unreadable == ""

    def test_unreadable_ignored_content_never_claims_a_complete_capture(self) -> None:
        (self.checkout / ".gitignore").write_text("notes.local\n", encoding="utf-8")
        (self.checkout / "notes.local").write_text("retain\n", encoding="utf-8")

        with patch(
            "teatree.core.cleanup.unshipped_work.git.full_worktree_diff",
            side_effect=CommandFailedError(["git", "add", "-N"], 128, "", "index refused"),
        ):
            work = probe_unshipped_work(self.checkout)

        assert work.unreadable
        assert not work.uncommitted_patch

    def test_deleted_remote_branch_is_not_evidence_of_a_pushed_tip(self) -> None:
        sha = self._commit_locally("once-pushed")
        _run_git("push", "-q", "origin", "feat", cwd=self.checkout)
        _run_git("update-ref", "-d", "refs/heads/feat", cwd=self.origin)
        assert _git_out("rev-parse", "refs/remotes/origin/feat", cwd=self.checkout).strip() == sha

        work = probe_unshipped_work(self.checkout)

        assert any(commit.startswith(sha[:7]) for commit in work.unpushed_commits)

    def test_stale_default_tracking_ref_keeps_inherited_history_unproven(self) -> None:
        other = self.checkout.parent / "other"
        _run_git("clone", "-q", str(self.origin), str(other), cwd=self.checkout.parent)
        _run_git("config", "user.email", "t@t", cwd=other)
        _run_git("config", "user.name", "t", cwd=other)
        (other / "new.txt").write_text("new\n", encoding="utf-8")
        _run_git("add", "-A", cwd=other)
        _run_git("commit", "-q", "-m", "another writer", cwd=other)
        _run_git("push", "-q", "origin", "main", cwd=other)

        work = probe_unshipped_work(self.checkout)

        assert work.unreadable == ""
        assert len(work.unpushed_commits) == 1
        assert work.unpushed_commits[0].endswith(" initial")
        assert "tracked.py" in work.commits_patch

    def test_unreachable_remote_preserves_the_local_result_and_marks_it_unverified(self) -> None:
        with patch("teatree.core.cleanup.unshipped_work.remote_head_shas", side_effect=RemoteReadError("offline")):
            work = probe_unshipped_work(self.checkout)

        assert work.unpushed_commits == []
        assert work.remote_unverified

    def test_staged_only_checkout_is_dirty_with_the_staged_hunk_in_the_patch(self) -> None:
        self._stage_only()
        assert _git_out("diff", cwd=self.checkout) == "", "fixture invalid: bare `git diff` must be blind here"

        work = probe_unshipped_work(self.checkout)

        assert work.exists
        assert work.dirty_paths == ["tracked.py"]
        assert "value = 2" in work.uncommitted_patch

    def test_unstaged_modification_is_dirty(self) -> None:
        (self.checkout / "tracked.py").write_text("value = 3\n", encoding="utf-8")

        work = probe_unshipped_work(self.checkout)

        assert work.dirty_paths == ["tracked.py"]
        assert "value = 3" in work.uncommitted_patch

    def test_untracked_file_is_recorded_as_dirty(self) -> None:
        (self.checkout / "scratch.md").write_text("notes\n", encoding="utf-8")

        work = probe_unshipped_work(self.checkout)

        assert work.dirty_paths == ["scratch.md"]

    def test_a_path_containing_a_space_is_recorded_verbatim(self) -> None:
        (self.checkout / "notes for later.md").write_text("notes\n", encoding="utf-8")

        work = probe_unshipped_work(self.checkout)

        assert work.dirty_paths == ["notes for later.md"]

    def test_a_rename_records_both_endpoints_not_an_arrow(self) -> None:
        _run_git("mv", "tracked.py", "renamed.py", cwd=self.checkout)

        work = probe_unshipped_work(self.checkout)

        assert work.dirty_paths == ["renamed.py", "tracked.py"]

    def test_unpushed_commits_are_captured_oldest_first(self) -> None:
        self._commit_locally("first")
        self._commit_locally("second")

        work = probe_unshipped_work(self.checkout)

        assert [line.split(maxsplit=1)[1] for line in work.unpushed_commits] == ["second", "first"]
        assert work.commits_patch.index("first") < work.commits_patch.index("second")

    def test_clean_synced_checkout_holds_nothing(self) -> None:
        work = probe_unshipped_work(self.checkout)

        assert not work.exists
        assert work.dirty_paths == []
        assert work.unpushed_commits == []

    def test_present_but_unreadable_checkout_counts_as_holding_work(self) -> None:
        not_a_repo = self.checkout.parent / "agent-notgit"
        not_a_repo.mkdir()

        work = probe_unshipped_work(not_a_repo)

        assert work.exists
        assert work.unreadable

    def test_absent_checkout_holds_nothing(self) -> None:
        work = probe_unshipped_work(self.checkout.parent / "does-not-exist")

        assert not work.exists


class TestWrongVenueIsNamedAsSuch(_CheckoutFixture):
    """A checkout whose admin dir belongs to another execution context.

    ``t3`` runs in Docker, so a container-created checkout records a gitdir the
    host cannot resolve, and git answers in the same words it uses for a directory
    that never held a repository. Reported as a repository verdict, the operator
    reads a broken worktree and hand-probes it; reported as a venue, they know to
    probe from the container instead.
    """

    def _misdirect_gitdir(self) -> Path:
        elsewhere = Path("/nonexistent-venue/clone/.git/worktrees/agent-deadbeef")
        (self.checkout / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")
        return elsewhere

    def test_unresolvable_gitdir_reports_the_venue_not_a_repository_verdict(self) -> None:
        elsewhere = self._misdirect_gitdir()

        work = probe_unshipped_work(self.checkout)

        assert work.exists, "a checkout this venue cannot read has not been proven empty"
        assert str(elsewhere) in work.unreadable
        assert "does not exist in this execution context" in work.unreadable
        assert "HEAD" not in work.unreadable, f"a venue miss is not a repository verdict: {work.unreadable}"

    def test_a_genuine_non_checkout_keeps_the_repository_verdict(self) -> None:
        not_a_repo = self.checkout.parent / "agent-notgit"
        not_a_repo.mkdir()

        work = probe_unshipped_work(not_a_repo)

        assert "execution context" not in work.unreadable, (
            "a dir that never claimed to be a checkout must not be excused as a venue miss"
        )


class TestCaptureWritesArtifactsAndRow(_CheckoutFixture):
    def _capture(self) -> UnshippedWorkRecord | None:
        return capture_unshipped_work(self.checkout, branch="feat", overlay="test", artifact_root=self.artifacts)

    def test_staged_only_capture_writes_the_four_artifacts(self) -> None:
        self._stage_only()

        record = self._capture()

        assert record is not None
        prefix = record.artifact_prefix
        assert "value = 2" in bundle_path(prefix, ".uncommitted.patch").read_text(encoding="utf-8")
        assert bundle_path(prefix, ".files").read_text(encoding="utf-8").split() == ["tracked.py"]
        assert bundle_path(prefix, ".commits.patch").read_text(encoding="utf-8") == ""
        assert bundle_path(prefix, ".uncommitted.patch").stat().st_mode & 0o077 == 0
        meta = bundle_path(prefix, ".meta").read_text(encoding="utf-8")
        assert f"worktree={self.checkout}" in meta
        assert "branch=feat" in meta
        assert "dirty=1 ahead=0" in meta

    def test_ignored_read_failure_retains_independent_partial_patches(self) -> None:
        (self.checkout / ".gitignore").write_text("notes.local\n", encoding="utf-8")
        _run_git("add", ".gitignore", cwd=self.checkout)
        _run_git("commit", "-q", "-m", "ignore notes", cwd=self.checkout)
        (self.checkout / "notes.local").write_text("unreadable content\n", encoding="utf-8")
        self._stage_only()
        actual_diff = git.full_worktree_diff

        def refuse_ignored(repo: str, base: str = "HEAD", *, also: Sequence[str] = ()) -> str:
            if also:
                raise CommandFailedError(["git", "add", "-N"], 128, "", "ignored file refused")
            return actual_diff(repo, base, also=also)

        with patch("teatree.core.cleanup.unshipped_work.git.full_worktree_diff", side_effect=refuse_ignored):
            record = self._capture()

        assert record is not None
        prefix = record.artifact_prefix
        assert bundle_path(prefix, UNREADABLE_SUFFIX).is_file()
        assert "value = 2" in bundle_path(prefix, ".partial.uncommitted.patch").read_text(encoding="utf-8")
        assert "ignore notes" in bundle_path(prefix, ".partial.commits.patch").read_text(encoding="utf-8")
        restored = restore_bundle(prefix, self.checkout, dry_run=True)
        assert not restored.ok
        assert ".partial.uncommitted.patch" in restored.render()

        recovered = self._capture()
        assert recovered is not None
        assert recovered.unreadable == ""
        assert not bundle_path(prefix, UNREADABLE_SUFFIX).exists()
        assert not bundle_path(prefix, ".partial.uncommitted.patch").exists()
        assert not bundle_path(prefix, ".partial.commits.patch").exists()

    def test_ignored_scan_error_retains_independent_partial_patches(self) -> None:
        self._commit_locally("local change")
        self._stage_only()

        with patch(
            "teatree.core.cleanup.unshipped_work.ignored_unregenerable",
            side_effect=PermissionError("ignored directory unreadable"),
        ):
            record = self._capture()

        assert record is not None
        prefix = record.artifact_prefix
        assert bundle_path(prefix, UNREADABLE_SUFFIX).is_file()
        assert "value = 2" in bundle_path(prefix, ".partial.uncommitted.patch").read_text(encoding="utf-8")
        assert "local change" in bundle_path(prefix, ".partial.commits.patch").read_text(encoding="utf-8")

    def test_capture_records_a_durable_row(self) -> None:
        sha = self._commit_locally("later")
        self._stage_only()

        record = self._capture()

        assert record is not None
        assert record.checkout_path == str(self.checkout)
        assert record.branch == "feat"
        assert record.overlay == "test"
        assert record.dirty_paths == ["tracked.py"]
        assert [line.split()[0] for line in record.unpushed_commits] == [sha[:7]]

    def test_recapture_updates_the_same_row(self) -> None:
        self._stage_only()
        self._capture()
        (self.checkout / "second.py").write_text("y = 1\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.checkout)

        record = self._capture()

        assert record is not None
        assert UnshippedWorkRecord.objects.count() == 1
        assert record.dirty_paths == ["second.py", "tracked.py"]

    def test_bundle_stem_survives_a_dot_in_the_checkout_name(self) -> None:
        dotted = self.checkout.parent / "agent-fix-v1.2"
        _run_git("worktree", "add", "-q", "-b", "dotted", str(dotted), cwd=self.clone)
        (dotted / "wip.txt").write_text("edit", encoding="utf-8")

        record = capture_unshipped_work(dotted, branch="dotted", artifact_root=self.artifacts)

        assert record is not None
        assert bundle_path(record.artifact_prefix, ".files").read_text(encoding="utf-8") == "wip.txt\n"

    def test_same_named_checkouts_do_not_share_a_bundle(self) -> None:
        self._stage_only()
        twin = self.checkout.parent / "twin" / self.checkout.name
        _run_git("worktree", "add", "-q", "-b", "twin-feat", str(twin), cwd=self.clone)
        (twin / "other.txt").write_text("other", encoding="utf-8")

        first = self._capture()
        second = capture_unshipped_work(twin, branch="twin-feat", artifact_root=self.artifacts)

        assert first is not None
        assert second is not None
        assert first.artifact_prefix != second.artifact_prefix

    def test_clean_checkout_captures_nothing(self) -> None:
        assert self._capture() is None
        assert not UnshippedWorkRecord.objects.exists()
        assert not self.artifacts.exists()


class TestSalvageBundleWithoutRecord(_CheckoutFixture):
    def test_writes_the_bundle_under_the_root_and_records_nothing(self) -> None:
        self._stage_only()

        prefix = write_salvage_bundle(self.checkout, branch="feat", root=self.artifacts)

        assert prefix is not None
        assert prefix.parent == self.artifacts
        assert "value = 2" in bundle_path(str(prefix), UNCOMMITTED_SUFFIX).read_text(encoding="utf-8")
        assert not UnshippedWorkRecord.objects.exists()

    def test_a_clean_checkout_has_no_bundle(self) -> None:
        assert write_salvage_bundle(self.checkout, branch="feat", root=self.artifacts) is None
        assert not self.artifacts.exists()

    def test_an_unwritable_root_has_no_bundle(self) -> None:
        self._stage_only()
        self.artifacts.write_text("a file, not a directory", encoding="utf-8")

        assert write_salvage_bundle(self.checkout, branch="feat", root=self.artifacts) is None


class TestBundleRoundTrips(_CheckoutFixture):
    """A bundle is only worth writing if it applies — assert the restore, not a byte count.

    The capture ran through ``git.run_strict``, whose ``.stdout.strip()`` left every
    patch unappliable (``corrupt patch``, rc=128) for as long as nothing read one
    back. ``tracked.py`` ends on a BLANK line on purpose: the strip ate that
    trailing context line whole, so the issue's suggested one-newline repair would
    still have produced a corrupt patch.
    """

    def _pristine_restore_target(self) -> Path:
        restore = self.checkout.parent / "restore"
        _run_git("worktree", "add", "-q", "--detach", str(restore), "origin/main", cwd=self.clone)
        return restore

    def _apply(self, prefix: str, suffix: str, into: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [_GIT, "-C", str(into), "apply", str(bundle_path(prefix, suffix))],
            capture_output=True,
            text=True,
            env=_clean_env(),
            check=False,
        )

    def test_every_captured_state_applies_and_restores_byte_exact(self) -> None:
        (self.checkout / "tracked.py").write_text("value = 1\n\n", encoding="utf-8")
        _run_git("commit", "-qam", "trailing blank line", cwd=self.checkout)
        (self.checkout / "tracked.py").write_text("value = 2\n\n", encoding="utf-8")
        _run_git("add", "tracked.py", cwd=self.checkout)
        (self.checkout / "tracked.py").write_text("value = 3\n\n", encoding="utf-8")
        (self.checkout / "scratch.md").write_text("notes only ever untracked\n", encoding="utf-8")
        record = capture_unshipped_work(self.checkout, branch="feat", artifact_root=self.artifacts)
        assert record is not None
        assert bundle_path(record.artifact_prefix, UNCOMMITTED_SUFFIX).read_text(encoding="utf-8").endswith(" \n"), (
            "fixture invalid: the patch must end on a blank CONTEXT line, the shape a strip destroys wholesale"
        )
        restore = self._pristine_restore_target()

        commits = self._apply(record.artifact_prefix, COMMITS_SUFFIX, restore)
        uncommitted = self._apply(record.artifact_prefix, UNCOMMITTED_SUFFIX, restore)

        assert commits.returncode == 0, commits.stderr
        assert uncommitted.returncode == 0, uncommitted.stderr
        for name in ("tracked.py", "scratch.md"):
            assert (restore / name).read_bytes() == (self.checkout / name).read_bytes(), name

    def test_untracked_content_is_captured_without_touching_the_checkout_index(self) -> None:
        before = _git_out("status", "--porcelain", cwd=self.checkout)
        (self.checkout / "scratch.md").write_text("notes\n", encoding="utf-8")

        work = probe_unshipped_work(self.checkout)

        assert "notes" in work.uncommitted_patch, "a force delete keeps only the filename otherwise"
        assert _git_out("status", "--porcelain", cwd=self.checkout) == before + "?? scratch.md\n", (
            "the checkout may be KEPT and live — its own index must be untouched"
        )

    def test_an_unreadable_untracked_route_degrades_to_the_tracked_only_delta(self) -> None:
        self._stage_only()

        with patch(
            "teatree.utils.git.full_worktree_diff",
            side_effect=CommandFailedError(["git", "add", "-A", "-N"], 128, "", "index refused"),
        ):
            work = probe_unshipped_work(self.checkout)

        assert not work.unreadable, "a refused add -N must not condemn the whole checkout as unreadable"
        assert "value = 2" in work.uncommitted_patch


class TestAFailedReadNeverOverwritesAGoodCapture(_CheckoutFixture):
    """Sweeping the same checkout from a venue that cannot resolve its gitdir.

    That sweep used to write a 0-byte patch over a real one and blank the row's
    file list — loud (the row and the doctor name the cause) but the good capture
    was gone, and capture now runs on every sweep.
    """

    def _capture(self) -> UnshippedWorkRecord | None:
        return capture_unshipped_work(self.checkout, branch="feat", overlay="test", artifact_root=self.artifacts)

    def _misdirect_gitdir(self) -> str:
        """Point the checkout's gitdir at a root this venue cannot resolve; return the good pointer."""
        pointer = self.checkout / ".git"
        owning_venue = pointer.read_text(encoding="utf-8")
        pointer.write_text("gitdir: /nonexistent-venue/clone/.git/worktrees/x\n", encoding="utf-8")
        return owning_venue

    def test_the_content_artifacts_and_the_row_survive_the_foreign_venue_sweep(self) -> None:
        self._stage_only()
        first = self._capture()
        assert first is not None
        good_patch = bundle_path(first.artifact_prefix, UNCOMMITTED_SUFFIX).read_bytes()
        assert good_patch, "fixture invalid: the first capture must hold real content"
        self._misdirect_gitdir()

        second = self._capture()

        assert second is not None
        assert bundle_path(first.artifact_prefix, UNCOMMITTED_SUFFIX).read_bytes() == good_patch
        assert bundle_path(first.artifact_prefix, ".files").read_text(encoding="utf-8") == "tracked.py\n"
        assert second.dirty_paths == ["tracked.py"], "a read this venue could not do proves nothing about the delta"
        assert second.unreadable

    def test_failed_bundle_write_does_not_claim_artifacts_exist(self) -> None:
        self._stage_only()

        with patch("teatree.core.cleanup.unshipped_work._write_bundle", side_effect=PermissionError("owner differs")):
            record = self._capture()

        assert record is not None
        assert record.artifact_prefix == ""
        assert "owner differs" in record.unreadable

    def test_the_cause_lands_on_its_own_key_and_a_later_good_read_clears_it(self) -> None:
        self._stage_only()
        record = self._capture()
        assert record is not None
        owning_venue = self._misdirect_gitdir()
        self._capture()
        marker = bundle_path(record.artifact_prefix, UNREADABLE_SUFFIX)
        assert "execution context" in marker.read_text(encoding="utf-8")

        (self.checkout / ".git").write_text(owning_venue, encoding="utf-8")
        recovered = self._capture()

        assert recovered is not None
        assert not recovered.unreadable
        assert not marker.exists()


class TestRecordDefaultsOmitsUnsaidFields:
    """``_record_defaults`` on an unreadable read — pure logic, no git or DB needed.

    A blank ``branch``/``overlay`` means the caller did not pass one (the orphan-worktree
    reaper calls with no ``overlay=`` at all), not that the checkout has none — so an
    unreadable read must OMIT the key rather than write an empty string over whatever a
    prior good capture recorded.
    """

    def test_a_blank_branch_is_omitted_not_written_empty(self) -> None:
        defaults = _record_defaults("", "test", Path("/prefix"), UnshippedWork(unreadable="boom"))

        assert "branch" not in defaults
        assert defaults.get("overlay") == "test"

    def test_a_blank_overlay_is_omitted_not_written_empty(self) -> None:
        defaults = _record_defaults("feat", "", Path("/prefix"), UnshippedWork(unreadable="boom"))

        assert "overlay" not in defaults
        assert defaults.get("branch") == "feat"

    def test_both_blank_leaves_only_the_prefix_and_cause(self) -> None:
        defaults = _record_defaults("", "", Path("/prefix"), UnshippedWork(unreadable="boom"))

        assert defaults == {"artifact_prefix": "/prefix", "unreadable": "boom"}


class TestCaptureRetriesATransientLock(TransactionTestCase):
    """The retry re-enters its own transaction, so it exists only outside one."""

    @pytest.fixture(autouse=True)
    def _staged_checkout(self, tmp_path: Path) -> None:
        self.artifacts = tmp_path / "artifacts"
        self.checkout = tmp_path / "checkout"
        self.checkout.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=self.checkout)
        _run_git("config", "user.email", "t@t", cwd=self.checkout)
        _run_git("config", "user.name", "t", cwd=self.checkout)
        (self.checkout / "tracked.py").write_text("value = 1\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.checkout)
        _run_git("commit", "-q", "-m", "initial", cwd=self.checkout)
        (self.checkout / "tracked.py").write_text("value = 2\n", encoding="utf-8")
        _run_git("add", "tracked.py", cwd=self.checkout)

    def test_a_transient_database_lock_is_retried_and_the_row_still_lands(self) -> None:
        real = UnshippedWorkRecord.objects.update_or_create
        attempts = itertools.count()

        def locked_once(**kwargs: Any) -> tuple[UnshippedWorkRecord, bool]:
            if next(attempts) == 0:
                raise database_failure()
            return real(**kwargs)

        with (
            sleep_recorded(),
            patch.object(UnshippedWorkRecord.objects, "update_or_create", side_effect=locked_once),
        ):
            record = capture_unshipped_work(self.checkout, branch="feat", overlay="test", artifact_root=self.artifacts)

        assert record is not None, "a transient lock must be retried, not dropped"
        assert record.dirty_paths == ["tracked.py"]


class TestCaptureNeverRaises(_CheckoutFixture):
    """The capture runs ahead of every teardown guard, so it must degrade, never raise.

    A control DB that is locked, unmigrated, or simply unreachable is a routine
    state on a box running concurrent agents — and this call sits ahead of the
    reaping decision, so an exception here wedges the teardown itself.
    """

    _LOGGER = "teatree.core.cleanup.unshipped_work"

    def _capture(self) -> UnshippedWorkRecord | None:
        return capture_unshipped_work(self.checkout, branch="feat", overlay="test", artifact_root=self.artifacts)

    def test_an_unwritable_control_db_degrades_to_a_logged_none(self) -> None:
        self._stage_only()

        with (
            patch.object(
                UnshippedWorkRecord.objects,
                "update_or_create",
                side_effect=ProgrammingError('relation "teatree_unshippedworkrecord" does not exist'),
            ),
            self.assertLogs(self._LOGGER, level="WARNING") as logs,
        ):
            assert self._capture() is None

        assert any(str(self.checkout) in line for line in logs.output), logs.output

    def test_an_unreachable_artifact_root_degrades_to_a_logged_none(self) -> None:
        self._stage_only()

        with (
            patch(
                "teatree.core.cleanup.unshipped_work.get_data_dir",
                side_effect=OSError("read-only file system"),
            ),
            self.assertLogs(self._LOGGER, level="WARNING") as logs,
        ):
            assert capture_unshipped_work(self.checkout, branch="feat") is None

        assert any(str(self.checkout) in line for line in logs.output), logs.output

    def test_an_unwritable_bundle_still_leaves_the_durable_row(self) -> None:
        self._stage_only()

        with patch(
            "teatree.core.cleanup.unshipped_work.Path.write_text",
            side_effect=OSError("no space left on device"),
        ):
            record = self._capture()

        assert record is not None, "the row is the durable half — a failed bundle must not lose it"
        assert record.dirty_paths == ["tracked.py"]
