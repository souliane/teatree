"""Liveness guard — skip an actively-worked item, against real git + DB.

Anti-vacuous: a live Session, an active Task, a git index.lock, and a recent
HEAD commit each mark the worktree LIVE; a settled worktree (old commit, no
session/task, not the CWD) is NOT live.
"""

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

import teatree.core.cleanup.cleanup_liveness as cl
from teatree.core.cleanup import process_table
from teatree.core.cleanup.cleanup_busy_guards import WorktreeBusyError, guard_live_worktree
from teatree.core.cleanup.cleanup_liveness import worktree_liveness
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.external_delivery import mark_external_delivery
from teatree.core.models.worktree_occupancy import acquire
from teatree.utils.throttled_log import reset_throttle
from tests._process_table_venue import this_process_in
from tests.teatree_core.cleanup._shared import _GIT, _clean_env, _run_git


class _LivenessFixture(TestCase):
    @pytest.fixture(autouse=True)
    def _repo(self, tmp_path: Path) -> None:
        self.wt_path = tmp_path / "wt"
        self.wt_path.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=self.wt_path)
        _run_git("config", "user.email", "t@t", cwd=self.wt_path)
        _run_git("config", "user.name", "t", cwd=self.wt_path)
        (self.wt_path / "f.txt").write_text("x\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.wt_path)
        # Backdate the commit to a fixed UTC instant so the recency signal does not
        # fire by default and the windowed assertions below are deterministic.
        stamp = "2020-01-01T00:00:00 +0000"
        env = {**_clean_env(), "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp}
        subprocess.run([_GIT, "-C", str(self.wt_path), "commit", "-q", "-m", "old"], check=True, env=env)
        self.commit_instant = datetime(2020, 1, 1, tzinfo=UTC)

    def _worktree(self) -> Worktree:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1", state=Ticket.State.WORK_STARTED)
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="repo",
            branch="feature",
            extra={"worktree_path": str(self.wt_path)},
        )


class TestLiveSignals(_LivenessFixture):
    def test_settled_worktree_is_not_live(self) -> None:
        verdict = worktree_liveness(self._worktree(), wt_path=self.wt_path)
        assert verdict.active is False

    def test_live_session_marks_active(self) -> None:
        worktree = self._worktree()
        Session.objects.create(overlay="test", ticket=worktree.ticket)  # ended_at null = live
        verdict = worktree_liveness(worktree, wt_path=self.wt_path)
        assert verdict.active is True
        assert "session" in verdict.reason

    def test_claimed_task_marks_active(self) -> None:
        worktree = self._worktree()
        session = Session.objects.create(overlay="test", ticket=worktree.ticket, ended_at=timezone.now())
        Task.objects.create(ticket=worktree.ticket, session=session, status=Task.Status.CLAIMED)
        verdict = worktree_liveness(worktree, wt_path=self.wt_path)
        assert verdict.active is True
        assert "task" in verdict.reason

    def test_completed_task_does_not_mark_active(self) -> None:
        worktree = self._worktree()
        session = Session.objects.create(overlay="test", ticket=worktree.ticket, ended_at=timezone.now())
        Task.objects.create(ticket=worktree.ticket, session=session, status=Task.Status.COMPLETED)
        assert worktree_liveness(worktree, wt_path=self.wt_path).active is False

    def test_git_index_lock_marks_active(self) -> None:
        worktree = self._worktree()
        git_dir = subprocess.run(
            [_GIT, "-C", str(self.wt_path), "rev-parse", "--absolute-git-dir"],
            check=True,
            capture_output=True,
            text=True,
            env=_clean_env(),
        ).stdout.strip()
        (Path(git_dir) / "index.lock").write_text("", encoding="utf-8")
        verdict = worktree_liveness(worktree, wt_path=self.wt_path)
        assert verdict.active is True
        assert "index.lock" in verdict.reason

    def test_recent_commit_marks_active(self) -> None:
        worktree = self._worktree()
        # `now` 3h after the commit, window 120m → commit is older than the cutoff → NOT recent.
        not_recent = self.commit_instant + timedelta(hours=3)
        assert worktree_liveness(worktree, wt_path=self.wt_path, now=not_recent, recent_minutes=120).active is False
        # `now` 30m after the commit, window 120m → within the window → recent → active.
        recent = self.commit_instant + timedelta(minutes=30)
        verdict = worktree_liveness(worktree, wt_path=self.wt_path, now=recent, recent_minutes=120)
        assert verdict.active is True
        assert "HEAD commit" in verdict.reason


class TestFsmTerminalBypass(_LivenessFixture):
    """The post-merge FSM teardown bypasses the two FSM-ceremony false positives.

    The merge transition itself mints the canonical phase session (busy-ticket) and
    writes the merge commit (recent-commit), so both fire spuriously the instant a
    ticket is done. ``fsm_terminal`` bypasses exactly those two; the genuine
    in-flight-operation guards (CWD, git index.lock) still fire.
    """

    def test_live_session_is_bypassed_on_fsm_terminal(self) -> None:
        worktree = self._worktree()
        Session.objects.create(overlay="test", ticket=worktree.ticket)  # the merge's own phase session
        assert worktree_liveness(worktree, wt_path=self.wt_path).active is True
        assert worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True).active is False

    def test_a_live_occupancy_lease_still_protects_post_merge_teardown(self) -> None:
        worktree = self._worktree()
        acquire(worktree, holder="manual-integration", holder_session="attended", lease_seconds=3600)

        verdict = worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True)

        assert verdict.active is True
        assert "manual-integration" in verdict.reason

    def test_forced_and_explicit_cleanup_cannot_ignore_a_live_occupancy_lease(self) -> None:
        worktree = self._worktree()
        acquire(worktree, holder="manual-integration", holder_session="attended", lease_seconds=3600)

        for force, respect in ((True, False), (False, False), (True, True)):
            with (
                self.subTest(force=force, respect=respect),
                pytest.raises(WorktreeBusyError, match="manual-integration"),
            ):
                guard_live_worktree(worktree, force=force, respect_liveness=respect)

        Worktree.objects.filter(pk=worktree.pk).update(occupancy_expires_at=timezone.now() - timedelta(seconds=1))
        guard_live_worktree(worktree, force=True, respect_liveness=False)
        assert worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True).active is False

    def test_open_session_ignored_under_fsm_terminal(self) -> None:
        # A RECENT open Session keeps the ad-hoc sweep off the worktree (an agent
        # may be mid-task in it); fsm_terminal bypasses it, because the merge
        # ceremony mints that very session. The staleness bound below is what
        # stops an ABANDONED open session from pinning the ad-hoc path forever.
        worktree = self._worktree()
        session = Session.objects.create(overlay="test", ticket=worktree.ticket)
        assert session.ended_at is None
        assert worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=False).active is True
        assert worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True).active is False

    def test_stale_open_session_no_longer_pins_the_ad_hoc_path(self) -> None:
        # The session-close defect: ``ended_at`` had no production writer, so
        # every ticket's session stayed open and the ad-hoc ``clean-all`` sweep
        # could never converge. The staleness bound retires an abandoned session
        # WITHOUT weakening the recent-session guard asserted above.
        worktree = self._worktree()
        session = Session.objects.create(overlay="test", ticket=worktree.ticket)
        Session.objects.filter(pk=session.pk).update(started_at=timezone.now() - timedelta(days=7))

        assert worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=False).active is False

    def test_recent_commit_is_bypassed_on_fsm_terminal(self) -> None:
        worktree = self._worktree()
        recent = self.commit_instant + timedelta(minutes=30)  # within the 120m window
        assert worktree_liveness(worktree, wt_path=self.wt_path, now=recent, recent_minutes=120).active is True
        bypassed = worktree_liveness(worktree, wt_path=self.wt_path, now=recent, recent_minutes=120, fsm_terminal=True)
        assert bypassed.active is False

    def test_git_index_lock_still_fires_on_fsm_terminal(self) -> None:
        worktree = self._worktree()
        git_dir = subprocess.run(
            [_GIT, "-C", str(self.wt_path), "rev-parse", "--absolute-git-dir"],
            check=True,
            capture_output=True,
            text=True,
            env=_clean_env(),
        ).stdout.strip()
        (Path(git_dir) / "index.lock").write_text("", encoding="utf-8")
        verdict = worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True)
        assert verdict.active is True
        assert "index.lock" in verdict.reason


class TestActiveDeliveryGuards(_LivenessFixture):
    """The active-delivery guards mark a worktree LIVE.

    Ported from the shared liveness predicate into the FSM-done reaper's
    ``worktree_liveness`` so the ad-hoc ``clean-all`` sweep never reaps a worktree
    that is delivering externally / freshly e2e-tested / pinned. Unlike busy-ticket
    and recent-commit these are NOT FSM-ceremony false positives (the merge mints
    none of them), so they MUST still fire on the ``fsm_terminal`` post-merge path —
    the reconciled reaper protects MORE than ``respect_liveness=False``,
    never less.
    """

    def test_external_delivery_lease_marks_active(self) -> None:
        worktree = self._worktree()
        mark_external_delivery(worktree.ticket)
        verdict = worktree_liveness(worktree, wt_path=self.wt_path)
        assert verdict.active is True
        assert "external-delivery lease" in verdict.reason

    def test_external_delivery_lease_still_fires_on_fsm_terminal(self) -> None:
        worktree = self._worktree()
        mark_external_delivery(worktree.ticket)
        verdict = worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True)
        assert verdict.active is True, "an external-delivery lease must survive the post-merge teardown"
        assert "external-delivery lease" in verdict.reason

    def test_recent_e2e_run_marks_active(self) -> None:
        worktree = self._worktree()
        worktree.last_e2e_run = timezone.now()
        worktree.save(update_fields=["last_e2e_run"])
        verdict = worktree_liveness(worktree, wt_path=self.wt_path)
        assert verdict.active is True
        assert "E2E" in verdict.reason

    def test_recent_e2e_run_still_fires_on_fsm_terminal(self) -> None:
        worktree = self._worktree()
        worktree.last_e2e_run = timezone.now()
        worktree.save(update_fields=["last_e2e_run"])
        verdict = worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True)
        assert verdict.active is True, "a recent E2E run must survive the post-merge teardown"
        assert "E2E" in verdict.reason

    def test_old_e2e_run_does_not_mark_active(self) -> None:
        worktree = self._worktree()
        worktree.last_e2e_run = self.commit_instant  # 2020 — far outside the recency window
        worktree.save(update_fields=["last_e2e_run"])
        assert worktree_liveness(worktree, wt_path=self.wt_path).active is False

    def test_reaper_pinned_marks_active(self) -> None:
        worktree = self._worktree()
        worktree.extra = {**worktree.extra, "reaper_pinned": True}
        worktree.save(update_fields=["extra"])
        verdict = worktree_liveness(worktree, wt_path=self.wt_path)
        assert verdict.active is True
        assert "pinned" in verdict.reason

    def test_reaper_pinned_still_fires_on_fsm_terminal(self) -> None:
        worktree = self._worktree()
        worktree.extra = {**worktree.extra, "reaper_pinned": True}
        worktree.save(update_fields=["extra"])
        verdict = worktree_liveness(worktree, wt_path=self.wt_path, fsm_terminal=True)
        assert verdict.active is True, "an explicit reaper_pinned must survive the post-merge teardown"
        assert "pinned" in verdict.reason


class TestCwdScanSeesOtherProcesses(TestCase):
    """The CWD liveness signal sees ANY process working inside the worktree, not just the reaper's own.

    An ad-hoc agent (a shell, editor, dev server) with its CWD inside a worktree
    is live work. Checking only ``Path.cwd()`` — the reaper's own process — missed
    it; the signal now scans ``/proc/*/cwd`` too.
    """

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _fake_proc_with_cwd(self, pid: str, cwd_target: Path) -> Path:
        proc = self._tmp_path / "proc"
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cwd").symlink_to(cwd_target)
        (proc / pid / "exe").symlink_to(cwd_target / "bin" / "process")
        (proc / "nonpid").mkdir()  # a non-numeric entry the scan must skip
        this_process_in(proc)
        return proc

    def test_scans_proc_for_foreign_process_cwd_inside_worktree(self) -> None:
        wt = self._tmp_path / "wt"
        wt.mkdir()
        proc = self._fake_proc_with_cwd("1234", wt)
        with patch.object(process_table, "_HOST_PROC_ROOT", proc):
            assert cl._any_process_cwd_within(wt.resolve()).fired is True

    def test_proc_scan_ignores_process_cwd_outside_worktree(self) -> None:
        wt = self._tmp_path / "wt"
        wt.mkdir()
        other = self._tmp_path / "other"
        other.mkdir()
        proc = self._fake_proc_with_cwd("1234", other)
        with patch.object(process_table, "_HOST_PROC_ROOT", proc):
            assert cl._any_process_cwd_within(wt.resolve()).fired is False

    def test_usable_table_with_unreadable_pids_is_a_negative_not_a_blind_probe(self) -> None:
        wt = self._tmp_path / "wt"
        wt.mkdir()
        table = process_table.ProcessTable(
            frozenset({self._tmp_path / "elsewhere"}), "/host-proc", ("one pid unreadable",)
        )
        with patch.object(cl, "read_process_table", return_value=table):
            answer = cl._any_process_cwd_within(wt)
        assert answer.fired is False
        assert answer.obstacle == ""

    def test_the_worktrees_raw_spelling_is_matched_when_resolving_would_miss(self) -> None:
        """Under the host bind mount the table holds HOST paths, which need not resolve in this namespace.

        Same harness as :meth:`test_scans_proc_for_foreign_process_cwd_inside_worktree`
        above, so a green there is the proof this one can detect what it looks for.
        """
        real = self._tmp_path / "real"
        real.mkdir()
        link = self._tmp_path / "link"
        link.symlink_to(real)
        proc = self._fake_proc_with_cwd("1234", link)
        with patch.object(process_table, "_HOST_PROC_ROOT", proc):
            assert cl._is_cwd(link).fired is True

    def test_worktree_liveness_marks_active_on_foreign_process_cwd(self) -> None:
        wt = self._tmp_path / "wt"
        wt.mkdir()
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/cwd", state=Ticket.State.WORK_STARTED)
        worktree = Worktree.objects.create(
            overlay="test", ticket=ticket, repo_path="repo", branch="feature", extra={"worktree_path": str(wt)}
        )
        with patch.object(cl, "_any_process_cwd_within", return_value=cl._GuardAnswer(fired=True)):
            verdict = worktree_liveness(worktree, wt_path=wt)
        assert verdict.active is True
        assert "CWD" in verdict.reason


class TestBlindGuardIsUnverifiableNotSettled(TestCase):
    """A guard that could not LOOK must not answer like one that looked and found nothing.

    Two of the five signals are structurally unable to fire in some venues: the CWD
    scan when no host-covering process table is reachable, and the ``index.lock``
    check when the gitdir will not resolve. Both collapsed onto
    ``LivenessVerdict(active=False, reason="")`` — byte-identical to a settled
    worktree — so a defence-in-depth guard that is absent reported as one that ran.
    """

    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        self._tmp_path = tmp_path
        self._caplog = caplog

    def _blind_table(self) -> Path:
        """A proc root with no pids — unusable in a container AND on a host."""
        blind = self._tmp_path / "blind-proc"
        blind.mkdir()
        return blind

    def _answering_table(self, cwd_target: Path) -> Path:
        proc = self._tmp_path / "proc"
        (proc / "1234").mkdir(parents=True)
        (proc / "1234" / "cwd").symlink_to(cwd_target)
        (proc / "1234" / "exe").symlink_to(cwd_target / "bin" / "process")
        this_process_in(proc)
        return proc

    def _worktree(self, wt: Path, slug: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url=f"https://example.com/issues/{slug}", state=Ticket.State.WORK_STARTED)
        return Worktree.objects.create(
            overlay="test", ticket=ticket, repo_path="repo", branch="feature", extra={"worktree_path": str(wt)}
        )

    def test_an_unreadable_process_table_is_unverifiable_not_not_live(self) -> None:
        wt = self._tmp_path / "wt"
        wt.mkdir()
        blind = self._blind_table()
        with (
            patch.object(process_table, "_HOST_PROC_ROOT", blind),
            patch.object(process_table, "_OWN_PROC_ROOT", blind),
        ):
            verdict = worktree_liveness(self._worktree(wt, "blind"), wt_path=wt)
        assert verdict.unverifiable is True
        assert "process" in verdict.reason
        # Disposition is unchanged: the blindness is reported, never promoted to a keep.
        assert verdict.active is False

    def test_control_a_table_that_answered_is_not_unverifiable(self) -> None:
        """The control: the ONLY difference is a proc table with a pid in it."""
        wt = self._tmp_path / "wt"
        wt.mkdir()
        elsewhere = self._tmp_path / "elsewhere"
        elsewhere.mkdir()
        with patch.object(process_table, "_HOST_PROC_ROOT", self._answering_table(elsewhere)):
            verdict = worktree_liveness(self._worktree(wt, "seeing"), wt_path=wt)
        assert verdict.unverifiable is False
        assert verdict.active is False
        assert verdict.reason == ""

    def test_the_blindness_is_logged_so_the_absence_is_reported(self) -> None:
        reset_throttle()
        wt = self._tmp_path / "wt"
        wt.mkdir()
        blind = self._blind_table()
        logger_name = "teatree.core.cleanup.cleanup_liveness"
        with (
            patch.object(process_table, "_HOST_PROC_ROOT", blind),
            patch.object(process_table, "_OWN_PROC_ROOT", blind),
            self._caplog.at_level("DEBUG", logger=logger_name),
        ):
            worktree_liveness(self._worktree(wt, "logged"), wt_path=wt)
        warnings = [r for r in self._caplog.records if r.name == logger_name and r.levelname == "WARNING"]
        assert warnings, "a guard that could not look must say so"
        assert "could not answer" in warnings[0].getMessage()

    def test_an_unresolvable_gitdir_is_unknown_not_no_lock(self) -> None:
        wt = self._tmp_path / "brokenwt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /nonexistent/worktrees/brokenwt\n", encoding="utf-8")
        answer = cl._git_lock_present(wt)
        assert answer.fired is False
        assert answer.unanswered is True

    def test_control_an_intact_gitdir_answers_no_lock(self) -> None:
        """The control: the same probe on a resolvable gitdir answers, and answers negative."""
        wt = self._tmp_path / "realwt"
        wt.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=wt)
        answer = cl._git_lock_present(wt)
        assert answer.fired is False
        assert answer.unanswered is False


def _pth(venv: Path, line: Path, *, name: str = "wt_probe.pth") -> Path:
    site = venv / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    pth = site / name
    pth.write_text(f"{line}\n", encoding="utf-8")
    return pth


class TestAnEditablePthNamingTheCheckoutKeepsIt(TestCase):
    """Reaping a checkout some venv still imports through breaks every import in that venv."""

    @pytest.fixture(autouse=True)
    def _clone_and_worktree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.clone = tmp_path / "clone"
        self.clone.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=self.clone)
        _run_git("config", "user.email", "t@t", cwd=self.clone)
        _run_git("config", "user.name", "t", cwd=self.clone)
        (self.clone / "f.txt").write_text("x\n", encoding="utf-8")
        _run_git("add", "-A", cwd=self.clone)
        _run_git("commit", "-q", "-m", "init", cwd=self.clone)
        self.wt_path = tmp_path / "wt"
        _run_git("worktree", "add", "-q", "-b", "feat", str(self.wt_path), cwd=self.clone)
        monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "tools"))

    def _liveness(self, wt_path: Path) -> cl.LivenessVerdict:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/2", state=Ticket.State.MERGED)
        worktree = Worktree.objects.create(
            overlay="test", ticket=ticket, repo_path="repo", branch="feat", extra={"worktree_path": str(wt_path)}
        )
        return worktree_liveness(worktree, wt_path=wt_path, fsm_terminal=True)

    def test_a_pth_in_the_source_clone_venv_keeps_the_checkout_and_names_it(self) -> None:
        pth = _pth(self.clone / ".venv", self.wt_path / "src")
        verdict = self._liveness(self.wt_path)
        assert verdict.active is True
        assert str(pth) in verdict.reason

    def test_a_pth_in_the_uv_tool_venv_keeps_the_checkout(self) -> None:
        pth = _pth(self.tmp / "tools" / "teatree", self.wt_path / "src", name="teatree.pth")
        verdict = self._liveness(self.wt_path)
        assert verdict.active is True
        assert str(pth) in verdict.reason

    def test_an_unreadable_pth_is_unverifiable_so_the_checkout_is_kept(self) -> None:
        (self.clone / ".venv" / "lib" / "python3.13" / "site-packages" / "unreadable.pth").mkdir(parents=True)
        assert cl.editable_pth_liveness(self.wt_path).unverifiable is True
        verdict = self._liveness(self.wt_path)
        assert verdict.unverifiable is True
        assert "could not be read" in verdict.reason

    def test_an_unreferenced_checkout_keeps_todays_verdict(self) -> None:
        _pth(self.clone / ".venv", self.tmp / "elsewhere")
        assert self._liveness(self.wt_path).active is False

    def test_a_venv_inside_the_checkout_itself_does_not_keep_it(self) -> None:
        _pth(self.clone / ".venv", self.clone / "src")
        assert self._liveness(self.clone).active is False
