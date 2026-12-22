"""The done-detection + analyze-before-wipe reaper, against real git under tmp_path.

These are the load-bearing regressions for the cleanup redesign:

- a MERGED ticket whose local branch ref was deleted is DONE via the FSM state
(no git probe), so it is wiped — the rc=128 fix that stranded ~76 worktrees;
- a WORK_STARTED ticket with a unique unpushed commit is NOT done, so it is KEPT, and
the removed snapshot path means NO ``t3-recover-*`` artifact is created anywhere;
- a done ticket whose worktree has a real uncommitted change is KEPT and reported
(the per-change analyze-before-wipe primary safety);
- a PR_OPENED ticket (PR still open) is NOT done; the guard keeps genuinely-ahead
unpushed work even on a done ticket; and the done-wipe tears the docker volumes down.
"""

import os
import subprocess
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.cleanup.cleanup import _EffectiveTarget
from teatree.core.cleanup.cleanup_liveness import LivenessVerdict, worktree_liveness
from teatree.core.cleanup.cleanup_result import CleanupResult
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.invocation_cwd import INVOCATION_CWD_ENV
from teatree.core.management.commands import workspace as workspace_mod
from teatree.core.models import Session, Ticket, UnshippedWorkRecord, Worktree
from teatree.core.overlays.review import RepoFixMode
from teatree.core.runners import worktree_start
from teatree.core.worktree import worktree_done
from teatree.core.worktree.branch_classification import RedundancyVerdict
from teatree.core.worktree.worktree_done import (
    ChangeAnalysis,
    ReapOutcome,
    analyze_worktree_changes,
    reap_done_worktree,
    reap_done_worktrees,
    worktree_is_done,
)
from teatree.core.worktree.worktree_emit import _effective_default_target, _verdict_provenance
from teatree.timeouts import CORE_DEFAULTS, DOCKER_COMPOSE_DOWN
from teatree.utils.git_sync import RemoteReadError, remote_head_shas
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git, forge_reporting, squash_then_base_evolved


class _ReaperFixture(TestCase):
    """A real ``main`` clone + bare ``origin`` + one worktree on ``feat-x``.

    Subclasses (or individual tests) push/merge/dirty the worktree to model each
    disposition, then drive :func:`reap_done_worktree`. The forge probes are
    neutralised (no ``gh``/``glab`` in the loop), so the deterministic patch-id /
    FSM-state signals decide — never a network call.
    """

    slug = "feat-x"

    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()

        self.remote = tmp_path / "remote.git"
        subprocess.run(
            [_GIT, "init", "-q", "--bare", "-b", "main", str(self.remote)],
            check=True,
            capture_output=True,
            env=_clean_env(),
        )

        self.repo_main = self.workspace / "myrepo"
        self.repo_main.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=self.repo_main)
        _run_git("config", "user.email", "t@t", cwd=self.repo_main)
        _run_git("config", "user.name", "t", cwd=self.repo_main)
        _run_git("remote", "add", "origin", str(self.remote), cwd=self.repo_main)
        (self.repo_main / "base.txt").write_text("base\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "initial", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

        self.wt_path = self.workspace / self.slug / "myrepo"
        _run_git("worktree", "add", "-q", "-b", self.slug, str(self.wt_path), cwd=self.repo_main)
        _run_git("config", "user.email", "t@t", cwd=self.wt_path)
        _run_git("config", "user.name", "t", cwd=self.wt_path)
        (self.wt_path / "feat.txt").write_text("feature work\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.wt_path)
        _run_git("commit", "-q", "-m", "feat: ship the feature", cwd=self.wt_path)

        # No git worktree, DB, or docker is destroyed against a real overlay: route
        # cleanup through the overlay-free teardown and stub the docker side-effect.
        monkeypatch.setattr("teatree.core.cleanup.cleanup.clone_root", lambda: self.workspace)
        monkeypatch.setattr("teatree.core.worktree.worktree_done.clone_root", lambda: self.workspace)
        monkeypatch.setattr("teatree.core.cleanup.cleanup._resolve_overlay_or_none", lambda _wt: None)
        monkeypatch.setattr("teatree.core.cleanup.cleanup.drop_db", lambda *_args, **_kwargs: None)
        self.docker_calls: list[tuple[str, bool]] = []
        monkeypatch.setattr(
            "teatree.core.runners.worktree_start.docker_compose_down",
            lambda project, **kw: self.docker_calls.append((project, bool(kw.get("remove_volumes")))),
        )
        # Neutralise the forge so the patch-id / FSM signals are the only deciders.
        monkeypatch.setattr("teatree.core.worktree.branch_classification.forge_for_repo", lambda _repo: "gitlab")
        monkeypatch.setattr("teatree.core.worktree.branch_classification.probe_host_cli", lambda *_a, **_k: "")
        monkeypatch.setattr(
            "teatree.core.worktree.branch_classification.find_open_pr_for_branch",
            lambda *_a, **_k: PrProbe.none(),
        )
        # These tests model SETTLED worktrees (cleanup's target), not live ones; the
        # liveness guard has its own dedicated tests, so neutralise it here.
        monkeypatch.setattr(
            "teatree.core.cleanup.reap_pre_gates.worktree_liveness",
            lambda *_a, **_k: LivenessVerdict(active=False),
        )

    def _make_worktree(self, state: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/2761", state=state)
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch=self.slug,
            extra={"worktree_path": str(self.wt_path), "clone_path": str(self.repo_main)},
        )

    def _push_branch(self) -> None:
        _run_git("push", "-q", "origin", self.slug, cwd=self.wt_path)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

    def _drop_local_branch_ref(self) -> None:
        _run_git("update-ref", "-d", f"refs/heads/{self.slug}", cwd=self.repo_main)

    def _reap(self, worktree: Worktree, *, dry_run: bool = False) -> object:
        return reap_done_worktree(worktree, workspace=self.workspace, dry_run=dry_run)

    def _tip(self) -> str:
        result = subprocess.run(
            [_GIT, "-C", str(self.wt_path), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            env=_clean_env(),
        )
        return result.stdout.strip()


class TestMergedDeletedRefWiped(_ReaperFixture):
    """A MERGED ticket whose branch ref was deleted is DONE via FSM state — wiped."""

    def test_merged_ticket_with_deleted_branch_ref_is_wiped(self) -> None:
        self._push_branch()  # HEAD now contained in origin/feat-x
        self._drop_local_branch_ref()  # dangling HEAD — the rc=128 probe failure
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(worktree)

        assert outcome.action == "wiped", outcome.label
        assert "ticket-state:merged" in outcome.label
        assert not self.wt_path.exists(), "merged + deleted-ref worktree must be reaped (the 76-leak fix)"
        assert not Worktree.objects.filter(pk=worktree.pk).exists()

    def test_done_signal_reads_fsm_state_without_touching_git(self) -> None:
        self._drop_local_branch_ref()
        signal = worktree_is_done(self._make_worktree(Ticket.State.MERGED))
        assert signal.done is True
        assert signal.source == "ticket-state:merged"

    def test_deleted_remote_and_local_branch_refs_keep_the_recovered_tip(self) -> None:
        self._push_branch()
        self._drop_local_branch_ref()
        _run_git("update-ref", "-d", f"refs/heads/{self.slug}", cwd=self.remote)
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(worktree)

        assert outcome.action == "kept"
        assert "no live remote ref" in outcome.label
        assert self.wt_path.is_dir()
        assert Worktree.objects.filter(pk=worktree.pk).exists()


class TestASourceTreeIsNeverReaped(_ReaperFixture):
    """A checkout that is a clone's main working tree, or the running image's source, is kept whatever its state."""

    def _merged_row_at(self, checkout: Path, branch: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/2762", state=Ticket.State.MERGED)
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch=branch,
            extra={"worktree_path": str(checkout), "clone_path": str(self.repo_main)},
        )

    def test_a_done_pushed_row_whose_checkout_is_its_clones_main_working_tree_is_kept(self) -> None:
        worktree = self._merged_row_at(self.repo_main, "main")

        outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "main working tree" in outcome.label
        assert (self.repo_main / "base.txt").is_file()
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_a_done_pushed_row_whose_checkout_is_the_image_source_dir_is_kept(self) -> None:
        self._push_branch()
        worktree = self._merged_row_at(self.wt_path, self.slug)

        with patch.dict("os.environ", {"FACTORY_CLONE_DIR": str(self.wt_path)}):
            outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "image's source" in outcome.label
        assert self.wt_path.is_dir()
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_control_a_linked_checkout_of_a_done_pushed_ticket_is_still_released(self) -> None:
        self._push_branch()
        worktree = self._merged_row_at(self.wt_path, self.slug)

        with patch.dict("os.environ", {"FACTORY_CLONE_DIR": str(self.repo_main)}):
            outcome = self._reap(worktree)

        assert outcome.action == "wiped", outcome.label
        assert not self.wt_path.exists()
        assert not Worktree.objects.filter(pk=worktree.pk).exists()


class TestNotDoneUnpushedKeptNoSnapshot(_ReaperFixture):
    """A WORK_STARTED ticket with unique unpushed work is NOT done — KEPT, no snapshot."""

    def test_started_with_unique_unpushed_commit_is_kept(self) -> None:
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)  # never pushed

        outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "not done" in outcome.label
        assert self.wt_path.exists(), "genuinely-unsynced work must never be destroyed"
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_no_recovery_snapshot_artifact_is_created_anywhere(self) -> None:
        self._reap(self._make_worktree(Ticket.State.WORK_STARTED))
        assert list(self.tmp_path.rglob("t3-recover-*")) == [], "the snapshot path is gone — no t3-recover-* dir"


class TestDoneButUncommittedKept(_ReaperFixture):
    """A done ticket whose worktree has a real uncommitted change is KEPT + reported."""

    def test_uncommitted_change_not_proven_redundant_keeps_worktree(self) -> None:
        self._push_branch()  # commits are redundant…
        (self.wt_path / "wip.txt").write_text("uncommitted work in progress\n", encoding="utf-8")  # …but this is not
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "uncommitted change" in outcome.label
        assert self.wt_path.exists()

    def test_ignored_file_keeps_done_checkout(self) -> None:
        self._push_branch()
        (self.repo_main / ".git" / "info" / "exclude").write_text("notes.local\n", encoding="utf-8")
        (self.wt_path / "notes.local").write_text("retain\n", encoding="utf-8")
        row = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(row)

        assert outcome.action == "kept", outcome.label
        assert "notes.local" in outcome.label
        assert (self.wt_path / "notes.local").read_text(encoding="utf-8") == "retain\n"

    def test_unanswerable_forge_keeps_done_checkout_in_dry_run(self) -> None:
        self._push_branch()
        row = self._make_worktree(Ticket.State.MERGED)

        with patch("teatree.core.cleanup.removal_proof.find_open_pr_for_branch", return_value=PrProbe.unknown()):
            outcome = self._reap(row, dry_run=True)

        assert outcome.action == "kept", outcome.label
        assert "forge cannot say" in outcome.label
        assert self.wt_path.is_dir()

    def test_deleted_remote_branch_without_fetch_keeps_live_checkout(self) -> None:
        self._push_branch()
        _run_git("update-ref", "-d", f"refs/heads/{self.slug}", cwd=self.remote)
        row = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(row)

        assert outcome.action == "kept", outcome.label
        assert self.wt_path.is_dir()


class TestDanglingHeadUncommittedKept(_ReaperFixture):
    """A dangling-HEAD worktree (branch ref deleted post-merge) with real uncommitted edits is KEPT.

    With no resolvable HEAD, ``git status`` reports every tracked file as a staged
    add — noise. The pre-fix code SKIPPED the dirt check entirely there and let the
    recovered-HEAD commit analysis (all commits redundant on origin) decide WIPE,
    destroying the unexamined uncommitted follow-up edit. The working tree is now
    diffed against the recovered last-HEAD SHA + an untracked scan, so genuine
    uncommitted work keeps the worktree.
    """

    def test_dangling_head_with_uncommitted_edit_is_kept(self) -> None:
        self._push_branch()  # every commit is redundant on origin/feat-x…
        self._drop_local_branch_ref()  # …and HEAD is now a dangling symref (rc=128)
        (self.wt_path / "wip.txt").write_text("uncommitted follow-up, on no remote\n", encoding="utf-8")
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "uncommitted change" in outcome.label
        assert self.wt_path.exists(), "a dangling-HEAD worktree with real uncommitted edits must not be wiped"


class TestReapTocTouGuard(_ReaperFixture):
    """A commit landing between the redundancy analysis and the force-wipe is not destroyed.

    ``reap_done_worktree`` proves redundancy, then the fingerprint and shared
    removal proof both recheck before the wipe.
    """

    def test_commit_landing_in_the_window_keeps_worktree(self) -> None:
        self._push_branch()
        worktree = self._make_worktree(Ticket.State.MERGED)

        def racing_analyze(wt: Worktree, *, workspace: Path, **_row: object) -> ChangeAnalysis:
            # A new commit lands AFTER head_at_analysis was captured, BEFORE the wipe.
            (self.wt_path / "late.txt").write_text("late-landing work\n", encoding="utf-8")
            _run_git("add", "-A", cwd=self.wt_path)
            _run_git("commit", "-q", "-m", "feat: late landing", cwd=self.wt_path)
            return ChangeAnalysis(proven_redundant=True)

        with patch(
            "teatree.core.worktree.worktree_done.analyze_worktree_changes",
            side_effect=racing_analyze,
        ):
            outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "changed during analysis" in outcome.label
        assert self._tip() in outcome.label, "the refusal names the tip the late commit moved HEAD to"
        assert self.wt_path.exists(), "a commit landing during analysis must not be force-wiped"

    def test_remote_ref_disappearing_after_analysis_stays_kept(self) -> None:
        self._push_branch()
        worktree = self._make_worktree(Ticket.State.MERGED)
        real_cleanup = worktree_done.cleanup_worktree

        def remote_deleted_before_cleanup(row: Worktree, *, force: bool, strict_hygiene: bool) -> CleanupResult:
            _run_git("update-ref", "-d", f"refs/heads/{self.slug}", cwd=self.remote)
            return real_cleanup(row, force=force, strict_hygiene=strict_hygiene)

        with patch.object(worktree_done, "cleanup_worktree", side_effect=remote_deleted_before_cleanup):
            outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert "no live remote ref" in outcome.label
        assert self.wt_path.exists()


class TestShippedIsNotDone(_ReaperFixture):
    """PR_OPENED (PR still open) is NOT a done state — the worktree is kept."""

    def test_shipped_ticket_is_not_done(self) -> None:
        self._push_branch()
        worktree = self._make_worktree(Ticket.State.PR_OPENED)

        signal = worktree_is_done(worktree)
        outcome = self._reap(worktree)

        assert signal.done is False
        assert signal.source == "not-done:pr_opened"
        assert outcome.action == "kept"
        assert self.wt_path.exists()


class TestOpenPrRefusesSquashMergedDone(_ReaperFixture):
    """A branch whose content matches origin/main but whose PR is still OPEN is NOT done.

    The squash-merged content heuristic (patch-id ``git cherry``) matches whenever a
    branch's current tip is content-equivalent to ``origin/main`` — including a branch
    whose PR is still OPEN and merely resembles the default branch. Reporting such a
    worktree ``done (squash-merged)`` is a false-done a sweep can act on to wipe live
    work. An open PR on the forge is positive proof the work is unfinished, so ``done``
    must be refused before the content heuristic is trusted.
    """

    def _land_branch_content_on_main(self) -> None:
        _run_git("merge", "-q", "--squash", self.slug, cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "squash: ship the feature (#2761)", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

    def test_open_pr_refuses_squash_merged_done(self) -> None:
        self._land_branch_content_on_main()  # tip is now patch-id present on origin/main
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)  # FSM not terminal → squash path decides

        # Sanity: with no open-PR signal the content heuristic DOES classify it done.
        assert worktree_is_done(worktree).source == "squash-merged"

        # The forge reports an OPEN PR for the branch → done must be refused.
        with patch(
            "teatree.core.worktree.branch_classification.find_open_pr_for_branch",
            return_value=PrProbe.found("https://forge/pr/7"),
        ):
            signal = worktree_is_done(worktree)
            outcome = self._reap(worktree)

        assert signal.done is False, signal.source
        assert outcome.action == "kept", outcome.label
        assert self.wt_path.exists(), "a worktree backing an OPEN PR must never be wiped"


class Test706GuardKeepsGenuinelyAheadOnDoneTicket(_ReaperFixture):
    """Even on a MERGED ticket, genuinely-ahead unpushed work is KEPT (CORRECTION 1)."""

    def test_merged_ticket_with_unpushed_unique_commit_is_kept(self) -> None:
        worktree = self._make_worktree(Ticket.State.MERGED)  # commit never pushed anywhere

        analysis = analyze_worktree_changes(worktree, workspace=self.workspace)
        outcome = self._reap(worktree)

        assert analysis.proven_redundant is False
        assert any("not provably on origin/main" in r for r in analysis.kept_reasons)
        assert outcome.action == "kept", outcome.label
        assert self.wt_path.exists()


class TestMergedPrDoesNotWipePostMergeWork(_ReaperFixture):
    """A merged PR does NOT authorise wiping post-merge commits not on origin/main.

    The deletion gate is content-based on the CURRENT tip (CORRECTION 1: every
    change PROVEN redundant by patch-id), so a branch that shipped a PR and then
    grew NEW commits — content absent from origin/main — is KEPT for salvage to a
    fresh PR, never wiped on the stale forge-merged signal alone. Regression: the
    ``_branch_pr_is_merged`` short-circuit used to return "redundant" here even when
    the current tip carried unique post-merge content, destroying that work.
    """

    def _land_original_on_main_then_add_post_merge_commit(self) -> None:
        # Squash the branch's original commit onto origin/main (the PR merge), so its
        # content is patch-id-present upstream …
        _run_git("merge", "-q", "--squash", self.slug, cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "squash: ship the feature (#2761)", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)
        # … then add NEW post-merge work whose content is NOT on origin/main.
        (self.wt_path / "post.txt").write_text("post-merge continued work\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.wt_path)
        _run_git("commit", "-q", "-m", "feat: continued work after the merge", cwd=self.wt_path)

    def test_post_merge_commit_with_merged_pr_is_kept(self) -> None:
        self._land_original_on_main_then_add_post_merge_commit()
        worktree = self._make_worktree(Ticket.State.MERGED)

        # The forge genuinely reports the branch merged (probe_host_cli yields a PR id),
        # so the REAL _branch_pr_is_merged returns True however it is imported — proving
        # the keep is content-on-current-tip, not the absence of a merged signal.
        with patch("teatree.core.worktree.branch_classification.probe_host_cli", return_value="42"):
            analysis = analyze_worktree_changes(worktree, workspace=self.workspace)
            outcome = self._reap(worktree)

        assert analysis.proven_redundant is False, analysis.kept_reasons
        assert any("not provably on origin/main" in r for r in analysis.kept_reasons)
        assert outcome.action == "kept", outcome.label
        assert self.wt_path.exists(), "post-merge work must never be wiped on a stale merged-PR signal"
        assert Worktree.objects.filter(pk=worktree.pk).exists()


class TestWipeRechecksTheWholeWorktreeNotJustHead(_ReaperFixture):
    """The pre-wipe TOCTOU re-check covers uncommitted work, not only the tip.

    ``cleanup_worktree(force=True)`` bypasses legacy guards. An agent
    saving a file mid-sweep moves no commit, so a tip-only bracket waved it through.
    The real analysis still decides redundancy here — only the timing of the
    concurrent write is injected.
    """

    def _reap_with_a_write_during_the_analysis(self, worktree: Worktree, filename: str) -> object:
        real_analyze = worktree_done.analyze_worktree_changes

        def _analyze_then_an_agent_writes(wt: Worktree, *, workspace: Path, **row: object) -> ChangeAnalysis:
            analysis = real_analyze(wt, workspace=workspace, **row)
            (self.wt_path / filename).write_text("work in flight\n", encoding="utf-8")
            return analysis

        with patch.object(worktree_done, "analyze_worktree_changes", _analyze_then_an_agent_writes):
            return self._reap(worktree)

    def test_an_edit_written_during_the_analysis_is_never_force_wiped(self) -> None:
        self._push_branch()
        self._drop_local_branch_ref()
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap_with_a_write_during_the_analysis(worktree, "wip.txt")

        assert outcome.action == "kept", outcome.label
        assert (self.wt_path / "wip.txt").exists(), "an edit written mid-sweep must survive"
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_a_regenerable_env_cache_write_still_wipes(self) -> None:
        """The bracket must not turn the reaper into a no-op on ordinary churn."""
        self._push_branch()
        self._drop_local_branch_ref()
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap_with_a_write_during_the_analysis(worktree, ".t3-env.cache")

        assert outcome.action == "wiped", outcome.label


class TestDoneWipeTearsDownDockerVolumes(_ReaperFixture):
    """The done-wipe runs ``docker compose down --volumes`` for the worktree's stack."""

    def test_wipe_invokes_docker_compose_down_with_volumes(self) -> None:
        self._push_branch()
        self._drop_local_branch_ref()
        worktree = self._make_worktree(Ticket.State.MERGED)

        self._reap(worktree)

        assert self.docker_calls, "the done-wipe must tear the worktree's docker stack down"
        assert all(remove_volumes for _project, remove_volumes in self.docker_calls), (
            "the done-wipe must pass remove_volumes=True so the worktree's docker volumes are reaped"
        )


def test_docker_compose_down_emits_volumes_flag_when_requested() -> None:
    """``docker compose down`` carries ``--volumes`` only when remove_volumes is set."""
    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stderr = ""

    with patch.object(worktree_start, "run_allowed_to_fail", lambda cmd, **_kw: calls.append(cmd) or _Result()):
        worktree_start.docker_compose_down("proj", remove_volumes=True)
        worktree_start.docker_compose_down("proj")

    assert "--volumes" in calls[0]
    assert "--volumes" not in calls[1]


_DOCKER = "docker"


class TestDockerComposeDownReportsItsOutcome:
    """The down tells the caller whether the containers actually went away."""

    class _Failed:
        returncode = 1
        stderr = "network in use\nError response from daemon: conflict"

    class _Down:
        returncode = 0
        stderr = ""

    def test_a_clean_down_reports_no_failure(self) -> None:
        with patch.object(worktree_start, "run_allowed_to_fail", lambda *_a, **_kw: self._Down()):
            assert worktree_start.docker_compose_down("proj") is None

    def test_a_nonzero_exit_reports_the_reason(self) -> None:
        with patch.object(worktree_start, "run_allowed_to_fail", lambda *_a, **_kw: self._Failed()):
            failure = worktree_start.docker_compose_down("proj")

        assert failure is not None
        assert "exit 1" in failure
        assert "conflict" in failure

    def test_a_timeout_reports_the_reason(self) -> None:
        expired = worktree_start.TimeoutExpired(_DOCKER, 30)

        def _time_out(*_args: object, **_kwargs: object) -> None:
            raise expired

        with patch.object(worktree_start, "run_allowed_to_fail", _time_out):
            failure = worktree_start.docker_compose_down("proj", timeout=30)

        assert failure is not None
        assert "timed out" in failure

    @pytest.mark.parametrize("installed", [False, True], ids=["missing", "not-executable"])
    def test_docker_must_run_to_confirm_shutdown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, installed: bool
    ) -> None:
        if installed:
            (tmp_path / "docker").touch(mode=0o600)
        monkeypatch.setenv("PATH", str(tmp_path))
        failure = worktree_start.docker_compose_down("proj")
        assert failure
        assert "docker" in failure.lower()

    def test_a_disabled_lifecycle_timeout_still_bounds_shutdown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        docker = tmp_path / "docker"
        docker.write_text("#!/bin/sh\nexec /bin/sleep 2\n")
        docker.chmod(0o700)
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setitem(CORE_DEFAULTS, DOCKER_COMPOSE_DOWN, 1)
        assert "timed out after 1s" in (worktree_start.docker_compose_down("proj", timeout=None) or "")


class TestDryRun(_ReaperFixture):
    """--dry-run lists what would wipe without removing."""

    def test_dry_run_lists_without_removing(self) -> None:
        self._push_branch()
        self._drop_local_branch_ref()
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(worktree, dry_run=True)

        assert outcome.action == "would-wipe", outcome.label
        assert self.wt_path.exists(), "dry-run must not remove the worktree"
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_reap_done_worktrees_sweep_returns_one_line_per_row(self) -> None:
        self._push_branch()
        self._drop_local_branch_ref()
        self._make_worktree(Ticket.State.MERGED)

        lines = reap_done_worktrees(self.workspace, dry_run=True)

        assert len(lines) == 1
        assert lines[0].startswith("WOULD WIPE")


class TestThePreviewAndTheWipeAskTheSameQuestion(_ReaperFixture):
    """With no overlay proof, a fresh checkout of an in-flight ticket is kept by the preview and the wipe alike."""

    def test_a_fresh_in_flight_checkout_is_kept_by_the_dry_run_and_by_the_real_run(self) -> None:
        _run_git("reset", "-q", "--hard", "origin/main", cwd=self.wt_path)
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)

        with (
            patch("teatree.core.overlay_loader.get_all_overlays", return_value={}),
            patch("teatree.core.cleanup.removal_proof.find_open_pr_for_branch", return_value=PrProbe.none()),
        ):
            preview = self._reap(worktree, dry_run=True)
            outcome = self._reap(worktree)

        assert (preview.action, outcome.action, self.wt_path.is_dir()) == ("kept", "kept", True), outcome.label


class TestEverySweepLineNamesItsCheckout(_ReaperFixture):
    def test_a_wipe_and_its_preview_name_the_checkout(self) -> None:
        """Django TestCase: real git wipe, dead release, and both previews."""
        self._push_branch()
        self._drop_local_branch_ref()
        worktree = self._make_worktree(Ticket.State.MERGED)
        suffix = f"[checkout: {self.wt_path}]"

        preview = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)
        assert len(preview) == 1
        assert preview[0].action == "would-wipe"
        assert preview[0].label.startswith("WOULD WIPE")
        with self.subTest(outcome="would-wipe"):
            assert preview[0].label.endswith(suffix)

        wiped = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=False)
        assert len(wiped) == 1
        assert wiped[0].action == "wiped", wiped[0].label
        with self.subTest(outcome="wiped"):
            assert wiped[0].label.endswith(suffix)

        self.wt_path.mkdir(parents=True)
        Worktree.objects.create(
            overlay="test",
            ticket=worktree.ticket,
            repo_path="myrepo",
            branch=self.slug,
            extra={"worktree_path": str(self.wt_path), "clone_path": str(self.repo_main)},
        )
        dead_preview = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)
        assert len(dead_preview) == 1
        assert dead_preview[0].action == "would-wipe"
        assert dead_preview[0].label.startswith("WOULD RELEASE")
        with self.subTest(outcome="would-release"):
            assert dead_preview[0].label.endswith(suffix)

        released = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=False)
        assert len(released) == 1
        assert released[0].action == "wiped"
        assert released[0].label.startswith("Released dead checkout")
        assert released[0].label.endswith(suffix)

    def test_a_kept_line_names_the_checkout(self) -> None:
        """Django TestCase: real unpushed branch through the detailed sweep."""
        self._make_worktree(Ticket.State.WORK_STARTED)

        outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)

        assert [outcome.action for outcome in outcomes] == ["kept"]
        assert outcomes[0].emit is not None
        assert outcomes[0].emit.unique_commit_shas
        assert outcomes[0].label.endswith(f"[checkout: {self.wt_path}]")

    def test_stored_checkout_path_wins_over_the_canonical_layout(self) -> None:
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)
        stored_path = self.workspace / "renamed" / "myrepo"
        stored_path.parent.mkdir()
        _run_git("worktree", "move", str(self.wt_path), str(stored_path), cwd=self.repo_main)
        worktree.extra["worktree_path"] = str(stored_path)
        worktree.save(update_fields=["extra"])

        outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)

        assert [outcome.action for outcome in outcomes] == ["kept"]
        assert outcomes[0].label.endswith(f"[checkout: {stored_path}]")

    def test_sweep_preserves_errors_while_naming_checkout(self) -> None:
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)
        self._push_branch()
        self._drop_local_branch_ref()
        Ticket.objects.filter(pk=worktree.ticket_id).update(state=Ticket.State.MERGED)
        with patch(
            "teatree.core.worktree.worktree_done.cleanup_worktree",
            return_value=CleanupResult(label="cleanup finished", errors=["volume removal failed"]),
        ):
            wiped = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=False)

        assert [outcome.action for outcome in wiped] == ["wiped"]
        assert wiped[0].errors == ["volume removal failed"]
        assert wiped[0].label.endswith(f"[checkout: {self.wt_path}]")

    def test_each_pre_gate_line_names_the_checkout(self) -> None:
        """Django TestCase: real settings and git, with fixture liveness injected."""
        self._make_worktree(Ticket.State.MERGED)
        _run_git("commit", "-q", "--amend", "--no-edit", "--author", "Colleague <>", cwd=self.wt_path)

        with (
            self.subTest(action="excluded"),
            # The row's overlay must be installed for its repo policy to be read at all.
            patch("teatree.core.cleanup.reap_pre_gates.OverlayConfigResolver.all_names", return_value=("test",)),
            patch("teatree.core.cleanup.reap_pre_gates.resolve_repo_fix_mode", return_value=RepoFixMode.REPORT),
        ):
            outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)
            assert [outcome.action for outcome in outcomes] == ["excluded"]
            assert outcomes[0].label.endswith(f"[checkout: {self.wt_path}]")

        with (
            patch("teatree.core.cleanup.reap_pre_gates.resolve_repo_fix_mode", return_value=RepoFixMode.FIX),
            patch(
                "teatree.core.cleanup.reap_pre_gates.worktree_liveness",
                return_value=LivenessVerdict(active=True, reason="live session"),
            ),
        ):
            outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)

        with self.subTest(action="active"):
            assert [outcome.action for outcome in outcomes] == ["active"]
            assert outcomes[0].label.endswith(f"[checkout: {self.wt_path}]")

    def test_an_error_line_names_the_checkout(self) -> None:
        """Django TestCase: malformed clone metadata fails through the real sweep."""
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)
        Worktree.objects.filter(pk=worktree.pk).update(
            extra={"worktree_path": str(self.wt_path), "clone_path": ["not-a-path"]}
        )

        outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)

        assert [outcome.action for outcome in outcomes] == ["error"]
        assert "row skipped, nothing wiped" in outcomes[0].label
        assert outcomes[0].label.endswith(f"[checkout: {self.wt_path}]")

    def test_an_unresolvable_checkout_still_reports_and_the_sweep_continues(self) -> None:
        """Django TestCase: malformed row followed by a real git checkout."""
        bad_ticket = Ticket.objects.create(issue_url="https://example.com/issues/bad", state=Ticket.State.MERGED)
        bad = Worktree.objects.create(
            overlay="test",
            ticket=bad_ticket,
            repo_path="myrepo",
            branch="bad",
            extra={"worktree_path": str(self.wt_path)},
        )
        Worktree.objects.filter(pk=bad.pk).update(extra=["not-a-dict"])
        self._make_worktree(Ticket.State.WORK_STARTED)

        outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=True)

        assert len(outcomes) == 2
        by_action = {outcome.action: outcome.label for outcome in outcomes}
        assert set(by_action) == {"error", "kept"}
        assert by_action["error"].endswith("[checkout: unresolvable]")
        assert by_action["kept"].endswith(f"[checkout: {self.wt_path}]")


class TestReaperGatesAndEmit(_ReaperFixture):
    """The ownership/liveness pre-gates route correctly, and kept items carry an emit record."""

    def test_kept_item_carries_an_emit_record(self) -> None:
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)  # not done → kept

        outcome = self._reap(worktree)

        assert outcome.action == "kept"
        assert outcome.emit is not None
        emit = outcome.emit
        assert emit.branch == self.slug
        assert emit.kind == "worktree"
        assert emit.unique_commit_shas, "the unique commit must be emitted for salvage"
        assert emit.credential_scan == "clean"
        assert emit.owner == "t"
        assert emit.last_commit_date, "the tip commit date must be emitted"
        assert emit.merged_with_post_merge_work is False

    def test_active_item_is_skipped_and_emitted(self) -> None:
        worktree = self._make_worktree(Ticket.State.MERGED)
        with patch(
            "teatree.core.cleanup.reap_pre_gates.worktree_liveness",
            return_value=LivenessVerdict(active=True, reason="ticket has a live session or active/claimed task"),
        ):
            outcome = self._reap(worktree)

        assert outcome.action == "active", outcome.label
        assert "live session" in outcome.label
        assert self.wt_path.exists(), "a live item must never be wiped"
        assert outcome.emit is not None
        assert outcome.emit.liveness

    def test_colleague_authored_item_is_excluded(self) -> None:
        from teatree.core.cleanup.cleanup_ownership import OwnershipVerdict

        worktree = self._make_worktree(Ticket.State.MERGED)
        with patch(
            "teatree.core.cleanup.reap_pre_gates.is_excluded_by_ownership",
            return_value=OwnershipVerdict(excluded=True, reason="colleague-authored (bob) on a product repo"),
        ):
            outcome = self._reap(worktree)

        assert outcome.action == "excluded", outcome.label
        assert "colleague-authored" in outcome.label
        assert self.wt_path.exists(), "a colleague's work must never be wiped"
        assert outcome.emit is not None


class TestStaleSessionReachesTheDonePath(_ReaperFixture):
    """End-to-end: an abandoned open Session must stop returning ACTIVE before done-detection.

    The consequence chain the session-close defect produced — never-written
    ``ended_at`` → ``has_active_work`` permanently true → ``reap_pre_gate``
    returning ACTIVE ahead of done-detection → ``clean-all`` never converging.
    These run the REAL liveness guard (the fixture's stub is restored per test).
    """

    def _reap_with_real_liveness(self, worktree: Worktree) -> object:
        with patch("teatree.core.cleanup.reap_pre_gates.worktree_liveness", worktree_liveness):
            return self._reap(worktree)

    def _backdate_head(self) -> None:
        """Age HEAD past the recent-commit window so the SESSION signal is the decider."""
        stamp = "2020-01-01T00:00:00 +0000"
        env = {**_clean_env(), "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp}
        subprocess.run(
            [_GIT, "-C", str(self.wt_path), "commit", "-q", "--amend", "--no-edit"],
            check=True,
            capture_output=True,
            env=env,
        )

    def test_merged_ticket_with_a_stale_session_is_wiped(self) -> None:
        self._backdate_head()
        self._push_branch()
        worktree = self._make_worktree(Ticket.State.MERGED)
        session = Session.objects.create(overlay="test", ticket=worktree.ticket)
        Session.objects.filter(pk=session.pk).update(started_at=timezone.now() - timedelta(days=7))

        outcome = self._reap_with_real_liveness(worktree)

        assert outcome.action == "wiped", outcome.label
        assert not self.wt_path.exists()

    def test_merged_ticket_with_a_recent_session_is_still_skipped(self) -> None:
        """The fail-CLOSED control: a genuinely live session keeps the worktree."""
        self._backdate_head()
        self._push_branch()
        worktree = self._make_worktree(Ticket.State.MERGED)
        Session.objects.create(overlay="test", ticket=worktree.ticket)

        outcome = self._reap_with_real_liveness(worktree)

        assert outcome.action == "active", outcome.label
        assert self.wt_path.exists()


class TestPostMergeWorkEmitTag(_ReaperFixture):
    """A merged-PR branch with post-merge work is KEPT and emitted tagged merged_with_post_merge_work."""

    def test_post_merge_kept_item_emit_is_tagged(self) -> None:
        _run_git("merge", "-q", "--squash", self.slug, cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "squash: ship the feature (#2761)", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)
        (self.wt_path / "post.txt").write_text("post-merge work\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.wt_path)
        _run_git("commit", "-q", "-m", "feat: continued after the merge", cwd=self.wt_path)
        worktree = self._make_worktree(Ticket.State.MERGED)

        with patch("teatree.core.worktree.branch_classification.probe_host_cli", return_value="42"):
            outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert outcome.emit is not None
        assert outcome.emit.merged_with_post_merge_work is True
        assert outcome.emit.unique_commit_shas, "post-merge SHAs must be emitted for a fresh PR"


class TestEmitVerdictProvenance(_ReaperFixture):
    """An empty ``unique_commit_shas`` must never mean two opposite things.

    A probe that could not run and a tip proven to hold nothing unique both leave
    the list empty; only ``content_verified`` tells the judgment skill which one it
    is looking at, and only the second may be routed to DELETE.
    """

    def _make_unresolvable_clone(self, state: str) -> Worktree:
        """A row whose clone cannot be found by NAME and whose checkout is gone.

        Both halves are needed. A stale ``clone_path`` alone is no longer
        unresolvable: the resolver asks git which clone the CHECKOUT belongs to,
        and an on-disk worktree answers. Genuinely unresolvable means there is
        nothing left to ask — no name match and no checkout.
        """
        worktree = self._make_worktree(state)
        worktree.repo_path = "ghostrepo"
        worktree.extra = {
            **worktree.extra,
            "clone_path": str(self.tmp_path / "moved-away" / "ghostrepo"),
            "worktree_path": str(self.tmp_path / "moved-away" / "gone-checkout"),
        }
        worktree.save(update_fields=["repo_path", "extra"])
        return worktree

    def test_an_unresolvable_clone_emits_an_unverified_record(self) -> None:
        outcome = self._reap(self._make_unresolvable_clone(Ticket.State.WORK_STARTED))

        assert outcome.action == "kept", outcome.label
        assert outcome.emit is not None
        assert outcome.emit.unique_commit_shas == [], "no probe ran, so no commit can be named"
        assert outcome.emit.content_verified is False
        assert outcome.emit.verdict_source == "clone-unresolvable"

    def test_a_stale_clone_path_over_a_live_checkout_is_now_verifiable(self) -> None:
        """The recovered case: the stored path moved away, but git still knows the clone.

        This is the bulk of what used to emit as ``clone-unresolvable`` — a row
        whose recorded clone path went stale while the worktree itself sat right
        there. It emitted an empty commit list with ``content_verified: false``,
        which reads identically to a branch proven to hold nothing.
        """
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)
        worktree.repo_path = "ghostrepo"
        worktree.extra = {**worktree.extra, "clone_path": str(self.tmp_path / "moved-away" / "ghostrepo")}
        worktree.save(update_fields=["repo_path", "extra"])

        outcome = self._reap(worktree)

        assert outcome.emit is not None
        assert outcome.emit.content_verified is True
        assert outcome.emit.verdict_source != "clone-unresolvable"

    def test_a_proven_redundant_record_still_emits_the_deletable_shape(self) -> None:
        _run_git("merge", "-q", "--squash", self.slug, cwd=self.repo_main)  # the tip's content ships…
        _run_git("commit", "-q", "-m", "squash: ship the feature (#2761)", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "main", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)
        (self.wt_path / "wip.txt").write_text("uncommitted work in progress\n", encoding="utf-8")  # …this keeps it
        worktree = self._make_worktree(Ticket.State.MERGED)

        outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        assert outcome.emit is not None
        assert outcome.emit.unique_commit_shas == []
        assert outcome.emit.content_verified is True
        assert outcome.emit.verdict_source == "cherry-zero-unique"


def test_inconclusive_verdict_over_a_real_clone_is_not_verified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([_GIT, "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True, env=_clean_env())

    inconclusive = RedundancyVerdict(redundant=False, forge_merged=False, source="inconclusive")

    assert _verdict_provenance(repo, inconclusive) == (False, "inconclusive")
    assert _verdict_provenance(repo, RedundancyVerdict(redundant=False, forge_merged=False)) == (True, "not-redundant")
    assert _verdict_provenance(tmp_path / "absent", inconclusive) == (False, "clone-unresolvable")


class TestSnapshotModulesRemoved:
    """The snapshot mechanism is gone — its modules no longer import."""

    def test_worktree_snapshot_module_is_removed(self) -> None:
        with pytest.raises(ModuleNotFoundError):
            __import__("teatree.core.worktree_snapshot")

    def test_worktree_recovery_module_is_removed(self) -> None:
        with pytest.raises(ModuleNotFoundError):
            __import__("teatree.core.worktree_recovery")


class TestNonMainDefaultThreading(TestCase):
    """N1: analyze resolves the repo's REAL default branch, never a hardcoded origin/main.

    Anti-vacuous: the worktree lives on a ``master``-default repo with a unique
    unpushed commit. The kept-reason must name ``origin/master`` — if the probe
    still compared against a hardcoded ``origin/main`` (a ref this repo does not
    have) the content gate would be inconclusive and the message would read
    ``origin/main``, so the assertion distinguishes the fix from the bug.
    """

    @pytest.fixture(autouse=True)
    def _master_repo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        self.remote = tmp_path / "remote.git"
        subprocess.run(
            [_GIT, "init", "-q", "--bare", "-b", "master", str(self.remote)],
            check=True,
            capture_output=True,
            env=_clean_env(),
        )
        self.repo_main = self.workspace / "myrepo"
        self.repo_main.mkdir()
        _run_git("init", "-q", "-b", "master", cwd=self.repo_main)
        _run_git("config", "user.email", "t@t", cwd=self.repo_main)
        _run_git("config", "user.name", "t", cwd=self.repo_main)
        _run_git("remote", "add", "origin", str(self.remote), cwd=self.repo_main)
        (self.repo_main / "base.txt").write_text("base\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.repo_main)
        _run_git("commit", "-q", "-m", "initial", cwd=self.repo_main)
        _run_git("push", "-q", "origin", "master", cwd=self.repo_main)
        _run_git("fetch", "-q", "origin", cwd=self.repo_main)

        self.wt_path = self.workspace / "feat" / "myrepo"
        _run_git("worktree", "add", "-q", "-b", "feat", str(self.wt_path), cwd=self.repo_main)
        _run_git("config", "user.email", "t@t", cwd=self.wt_path)
        _run_git("config", "user.name", "t", cwd=self.wt_path)
        (self.wt_path / "feat.txt").write_text("unique work\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.wt_path)
        _run_git("commit", "-q", "-m", "feat: unique unpushed work", cwd=self.wt_path)

        monkeypatch.setattr("teatree.core.worktree.worktree_done.clone_root", lambda: self.workspace)
        monkeypatch.setattr("teatree.core.worktree.branch_classification.probe_host_cli", lambda *_a, **_k: "")

    def _worktree(self) -> Worktree:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/n1", state=Ticket.State.MERGED)
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch="feat",
            extra={"worktree_path": str(self.wt_path), "clone_path": str(self.repo_main)},
        )

    def test_effective_default_target_resolves_the_real_default(self) -> None:
        assert _effective_default_target(self.repo_main) == "origin/master"

    def test_unpushed_keep_reason_names_the_real_default_branch(self) -> None:
        analysis = analyze_worktree_changes(self._worktree(), workspace=self.workspace)
        assert analysis.proven_redundant is False
        assert any("origin/master" in r for r in analysis.kept_reasons), analysis.kept_reasons
        assert not any("origin/main" in r for r in analysis.kept_reasons), analysis.kept_reasons


class TestCaptureCoversEveryDisposition(_ReaperFixture):
    """The sweep observes a KEPT row's work, not only a torn-down one's.

    The capture ran solely inside teardown, so the one disposition that never
    tears anything down — a row the sweep KEEPS because its ticket is open —
    wrote no record, and the surfacing half had nothing to age.
    """

    @pytest.fixture(autouse=True)
    def _capture_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.cleanup.unshipped_work.get_data_dir", lambda *_a, **_k: tmp_path / "captures")

    def test_a_kept_open_ticket_row_is_captured_so_the_doctor_can_age_it(self) -> None:
        (self.wt_path / "stranded.txt").write_text("exists on one disk and nowhere else\n", encoding="utf-8")
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)

        outcome = self._reap(worktree)

        assert outcome.action == "kept", outcome.label
        record = UnshippedWorkRecord.objects.get(checkout_path=str(self.wt_path))
        assert "stranded.txt" in record.dirty_paths

    def test_an_active_row_the_pre_gate_skips_is_captured_before_the_gate_decides(self) -> None:
        (self.wt_path / "stranded.txt").write_text("live, and still unshipped\n", encoding="utf-8")
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)

        with patch(
            "teatree.core.cleanup.reap_pre_gates.worktree_liveness",
            return_value=LivenessVerdict(active=True, reason="a session is live in it"),
        ):
            outcome = self._reap(worktree)

        assert outcome.action == "active", outcome.label
        assert UnshippedWorkRecord.objects.filter(checkout_path=str(self.wt_path)).exists()

    def test_a_dry_run_preview_records_nothing(self) -> None:
        (self.wt_path / "stranded.txt").write_text("preview must stay side-effect free\n", encoding="utf-8")
        worktree = self._make_worktree(Ticket.State.WORK_STARTED)

        self._reap(worktree, dry_run=True)

        assert not UnshippedWorkRecord.objects.exists()

    def test_sweep_reads_live_remote_state_for_each_checkout(self) -> None:
        self._make_worktree(Ticket.State.WORK_STARTED)
        sibling = self.workspace / "feat-y" / "myrepo"
        _run_git("worktree", "add", "-q", "-b", "feat-y", str(sibling), cwd=self.repo_main)
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/2762", state=Ticket.State.WORK_STARTED)
        Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="myrepo",
            branch="feat-y",
            extra={"worktree_path": str(sibling), "clone_path": str(self.repo_main)},
        )

        with (
            patch("teatree.core.cleanup.unshipped_work.remote_head_shas", wraps=remote_head_shas) as read,
            patch(
                "teatree.core.cleanup.reap_pre_gates.worktree_liveness",
                return_value=LivenessVerdict(active=True, reason="agent holds checkout"),
            ),
        ):
            outcomes = worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=False)

        assert len(outcomes) == 2
        assert read.call_count == 2

        with (
            patch(
                "teatree.core.cleanup.unshipped_work.remote_head_shas", side_effect=RemoteReadError("offline")
            ) as failed_read,
            patch(
                "teatree.core.cleanup.reap_pre_gates.worktree_liveness",
                return_value=LivenessVerdict(active=True, reason="agent holds checkout"),
            ),
        ):
            worktree_done.reap_done_worktrees_detailed(self.workspace, dry_run=False)

        assert failed_read.call_count == 2


def test_effective_default_target_failsafe_to_main_on_unresolvable(tmp_path: Path) -> None:
    """An unresolvable default (the path is not a git repo) fails safe to origin/main.

    The downstream content gate fails CLOSED on a missing target (``git cherry``
    is inconclusive), so a wrong/missing base keeps the worktree rather than
    wiping it.
    """
    assert _effective_default_target(tmp_path / "not-a-repo") == "origin/main"


class TestUnpushedCommitReasonsLadder:
    """The wipe-analysis commit proof consults the full landed ladder.

    A
    squash-then-base-evolved branch (patch-id and tree both stale) is proven
    redundant by the forge's merge record at the exact tip — and by nothing less.
    """

    def _target(self, work: Path) -> _EffectiveTarget:
        return _EffectiveTarget(ref="feature", probe_repo=str(work), branch_to_delete="feature", label="feature")

    def test_forge_merged_at_the_exact_tip_proves_redundant(self, tmp_path: Path) -> None:
        work, tip = squash_then_base_evolved(tmp_path)

        with forge_reporting(merged_head_sha=tip):
            reasons = worktree_done._unpushed_commit_reasons(work, self._target(work), default_target="origin/main")

        assert reasons == []

    def test_no_forge_evidence_keeps_the_reason(self, tmp_path: Path) -> None:
        work, _tip = squash_then_base_evolved(tmp_path)

        with forge_reporting():
            reasons = worktree_done._unpushed_commit_reasons(work, self._target(work), default_target="origin/main")

        assert reasons, "no evidence anywhere — the branch must stay kept, with its reason"


class _KilledMidSweep(BaseException):
    """What a timeout does to a sweep: nothing after it runs, no handler sees it."""


class TestASweepCutOffMidRunHasAlreadyReportedItsFinishedRows(TestCase):
    def _row(self, state: str, branch: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url=f"https://example.com/issues/{branch}", state=state)
        return Worktree.objects.create(overlay="test", ticket=ticket, repo_path="myrepo", branch=branch)

    def test_clean_all_and_emit_stream_finished_rows_before_in_flight_ones(self) -> None:
        in_flight = self._row(Ticket.State.WORK_STARTED, "in-flight")
        self._row(Ticket.State.RETRO_RECORDED, "finished")

        def reap(worktree: Worktree, **_kwargs: object) -> ReapOutcome:
            if worktree.pk == in_flight.pk:
                raise _KilledMidSweep
            return ReapOutcome("kept", f"KEPT '{worktree.branch}'")

        for args in (("clean-all", "--dry-run"), ("emit",)):
            progress = StringIO()
            with (
                self.subTest(command=args[0]),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(workspace_mod, "_worktree_root", return_value=Path(tmp)),
                patch.object(worktree_done, "reap_done_worktree", side_effect=reap),
                pytest.raises(_KilledMidSweep),
            ):
                call_command("workspace", *args, stderr=progress)
            assert "[1/2] KEPT 'finished'" in progress.getvalue()


class TestCleanAllRemovesOnlyCheckoutsOfFinishedTicketsWithNothingUnpushed(_ReaperFixture):
    """The clean verb tells the checkouts of tickets in flight from leftovers, and never drops unpushed work."""

    def _clean_all(self) -> None:
        clean_all = "teatree.core.management.commands._workspace.clean_all"
        with (
            patch.object(workspace_mod, "_worktree_root", return_value=self.workspace),
            patch(f"{clean_all}.drop_orphan_databases", return_value=[]),
            patch(f"{clean_all}.reap_orphan_isolated_worktree_roots", return_value=[]),
            patch(f"{clean_all}._wh.prune_dslr_snapshots_skipping", return_value=[]),
            patch(f"{clean_all}._wh.dslr_tenants_in_use", return_value=set()),
            patch.dict(os.environ, {INVOCATION_CWD_ENV: str(self.repo_main)}),
        ):
            call_command("workspace", "clean-all")

    def _empty_the_branch(self) -> None:
        _run_git("reset", "-q", "--hard", "origin/main", cwd=self.wt_path)

    def _assert_removed(self, worktree: Worktree) -> None:
        self._clean_all()

        assert not self.wt_path.exists()
        assert not Worktree.objects.filter(pk=worktree.pk).exists()

    def _assert_kept(self, worktree: Worktree) -> None:
        self._clean_all()

        assert self.wt_path.is_dir()
        assert Worktree.objects.filter(pk=worktree.pk).exists()

    def test_a_merged_ticket_whose_branch_is_pushed_loses_its_checkout(self) -> None:
        self._push_branch()
        self._assert_removed(self._make_worktree(Ticket.State.MERGED))

    def test_a_closed_ticket_whose_branch_is_pushed_loses_its_checkout(self) -> None:
        self._push_branch()
        self._assert_removed(self._make_worktree(Ticket.State.IGNORED))

    def test_a_delivered_ticket_whose_branch_is_empty_loses_its_checkout(self) -> None:
        self._empty_the_branch()
        self._assert_removed(self._make_worktree(Ticket.State.DELIVERED))

    def test_a_closed_ticket_with_a_commit_on_no_remote_keeps_its_checkout(self) -> None:
        self._assert_kept(self._make_worktree(Ticket.State.IGNORED))

    def test_a_ticket_in_flight_keeps_its_checkout_even_when_its_branch_is_pushed(self) -> None:
        self._push_branch()
        self._assert_kept(self._make_worktree(Ticket.State.CODED))
