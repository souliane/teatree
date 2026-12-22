"""A remote that cannot be read is retried, named with its branch, head and git's message, and never read as published."""

import subprocess
from collections import Counter
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.cleanup_proof import live_remote
from teatree.core.forge_push import PushOutcome, push_branch
from teatree.core.models import Ticket
from teatree.forge_writer.rules.push import NOTE_PREFIX
from teatree.started_tickets import intake, push_job, recovery, report, shipping_hold
from teatree.started_tickets import stranded as stranded_module
from teatree.started_tickets.sweep import sweep
from teatree.utils.git_run import run_with_status
from tests._stranded_fixtures import (
    BRANCH,
    Slot,
    git,
    push_jobs,
    pushes_of,
    record_checkout,
    run_worker,
    stand_no_worker_up,
    stranded,
)
from tests.teatree_started_tickets.test_started_tickets import _ago, _failed, _owner_questions, _pending, _started

GIT_SAID = "fatal: unable to access 'https://gitlab.com/example-group/example-product.git/': Could not resolve host"
SECOND_REPO = "example-client"


class FlakyRemote:
    """The network boundary: each clone's first ``failures`` ls-remote calls fail with git's message, then git answers."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.asked: Counter[str] = Counter()

    def __call__(
        self, *, repo: str, args: list[str], env: dict[str, str] | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "ls-remote":
            self.asked[repo] += 1
            if self.asked[repo] <= self.failures:
                return subprocess.CompletedProcess(args, 128, "", GIT_SAID)
        return run_with_status(repo=repo, args=args, env=env, timeout=timeout)


def _outcomes() -> dict[int, object]:
    return {outcome.ticket: outcome for outcome in sweep()}


class TestAFinishedRoundWhoseRemoteReadFailsOnceIsStillPushed(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slots(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        self.second = Slot.build(tmp_path, repo=SECOND_REPO)
        stand_no_worker_up(tmp_path, monkeypatch)

    def test_a_coded_and_a_review_requested_ticket_are_both_stranded_and_pushed_in_one_sweep(self) -> None:
        coded = stranded(self.slot, 901, Ticket.State.CODED)
        review = _started(902, state=Ticket.State.REVIEW_REQUESTED)
        record_checkout(review, self.second, repo=SECOND_REPO)
        remote = FlakyRemote(failures=1)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(stranded_module.get_overlay("t3-teatree").config, "sweep_listing_reuse_seconds", 0.0)
            patched.setattr(live_remote, "run_with_status", remote)
            outcomes = _outcomes()
        run_worker()

        assert (outcomes[coded.pk].kind, outcomes[review.pk].kind) == ("stranded", "stranded")
        assert (self.slot.origin_head, self.second.origin_head) == (self.slot.local_head, self.second.local_head)
        assert min(remote.asked.values()) >= 2


class TestARemoteThatNeverAnswersRecoversWithoutAnOwnerCard(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)
        self.remote = FlakyRemote(failures=99)
        monkeypatch.setattr(live_remote, "run_with_status", self.remote)

    def _report_line(self, ticket: Ticket) -> list[str]:
        out = StringIO()
        call_command("started_tickets", "report", stdout=out)
        [line] = [line for line in out.getvalue().splitlines() if line.startswith(f"{ticket.pk}\t")]
        return line.split("\t")

    def test_the_report_names_the_verdict_the_branch_the_head_and_git_s_message_after_the_bounded_tries(self) -> None:
        ticket = stranded(self.slot, 903, Ticket.State.CODED)

        with patch.object(stranded_module.get_overlay("t3-teatree").config, "sweep_listing_reuse_seconds", 0.0):
            _pk, _state, kind, action, _url, reason = self._report_line(ticket)

        assert kind == "unreadable"
        assert action.startswith("would read the remote of " + BRANCH)
        assert BRANCH in reason
        assert self.slot.local_head[:8] in reason
        assert "Could not resolve host" in reason
        assert f"after {stranded_module.READ_ATTEMPTS} tries" in reason
        assert self.remote.asked[str(self.slot.path)] == stranded_module.READ_ATTEMPTS
        assert (push_jobs(), self.slot.origin_head != self.slot.local_head) == ([], True)

    def test_a_first_failed_sweep_pushes_nothing_asks_no_one_and_keeps_the_failure(self) -> None:
        ticket = stranded(self.slot, 904, Ticket.State.CODED)

        outcome = _outcomes()[ticket.pk]

        ticket.refresh_from_db()
        assert outcome.kind == "unreadable"
        assert "cooling down" in outcome.action
        assert (push_jobs(), _owner_questions()) == ([], [])
        assert "Could not resolve host" in ticket.extra[recovery.RECOVERY_KEY]["remote"]["failure"]

    def test_ticks_inside_the_cooldown_do_not_read_the_broken_remote_again(self) -> None:
        ticket = stranded(self.slot, 910, Ticket.State.CODED)
        _outcomes()
        before = self.remote.asked[str(self.slot.path)]

        outcome = _outcomes()[ticket.pk]

        assert outcome.kind == "waiting"
        assert self.remote.asked[str(self.slot.path)] == before

    def test_an_unreadable_ticket_is_named_in_the_idle_summary_and_goes_before_new_intake(self) -> None:
        ticket = stranded(self.slot, 908, Ticket.State.CODED)

        assert report.idle_summary().tickets == (f"{shipping_hold.ticket_name(ticket)} (remote unreadable)",)
        assert intake.assess("t3-teatree", 3).moves_on_first == (ticket.issue_url,)
        assert intake.started_work_holds_intake("another-overlay", 3) == ""

    def test_a_persistent_failure_enters_automatic_recovery_without_an_owner_card(self) -> None:
        ticket = stranded(self.slot, 905, Ticket.State.CODED)
        first = _outcomes()[ticket.pk]
        second = _outcomes()[ticket.pk]

        assert "cooling down" in first.action
        assert second.kind == "waiting"
        ticket.refresh_from_db()
        failure = ticket.extra["factory_operational_recovery"]["remote"]["failure"]
        assert "could not read the remote" in failure
        assert self.slot.local_head[:8] in failure
        assert "Could not resolve host" in failure
        assert _owner_questions() == []

    def test_a_long_gap_never_resets_the_remote_recovery_budget(self) -> None:
        ticket = stranded(self.slot, 906, Ticket.State.CODED)
        ticket.merge_extra(
            set_keys={
                recovery.RECOVERY_KEY: {
                    "remote": {
                        "retries": 2,
                        "debugging": 0,
                        "after": _ago(3).isoformat(),
                        "failure": GIT_SAID,
                    }
                }
            }
        )

        outcome = _outcomes()[ticket.pk]

        ticket.refresh_from_db()
        assert outcome.action.startswith("read the remote of")
        assert _owner_questions() == []
        assert ticket.extra[recovery.RECOVERY_KEY]["remote"]["retries"] == 3


class TestARemoteThatAnswersAgainRestoresItsBudget(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _after_an_unreadable_remote(self, number: int) -> Ticket:
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        ticket.merge_extra(
            set_keys={
                recovery.RECOVERY_KEY: {
                    "remote": {"retries": 3, "debugging": 1, "after": _ago(3).isoformat(), "failure": GIT_SAID}
                }
            }
        )
        return ticket

    def test_a_branch_found_published_ends_the_recovery_without_a_new_halt(self) -> None:
        ticket = self._after_an_unreadable_remote(911)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        outcome = _outcomes()[ticket.pk]

        ticket.refresh_from_db()
        assert outcome.kind == "idle"
        assert "remote" not in ticket.extra.get(recovery.RECOVERY_KEY, {})
        assert (push_jobs(), _owner_questions()) == ([], [])

    def test_a_remote_that_answers_with_work_still_owed_restores_the_budget_and_queues_the_push(self) -> None:
        ticket = self._after_an_unreadable_remote(912)

        outcome = _outcomes()[ticket.pk]

        ticket.refresh_from_db()
        assert outcome.kind == "stranded"
        assert "remote" not in ticket.extra.get(recovery.RECOVERY_KEY, {})
        assert len(push_jobs()) == 1

    def test_a_failed_attempt_that_names_the_remote_of_a_published_branch_is_never_parked(self) -> None:
        ticket = self._after_an_unreadable_remote(914)
        ticket.merge_extra(
            set_keys={
                recovery.RECOVERY_KEY: {
                    "remote": {"retries": 3, "debugging": 3, "after": _ago(3).isoformat(), "failure": GIT_SAID}
                }
            }
        )
        _failed(ticket, "testing", error="the remote could not be read: could not resolve host")
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

        outcome = _outcomes()[ticket.pk]

        ticket.refresh_from_db()
        assert outcome.kind == "halted"
        assert "remote" not in recovery.states(ticket)
        assert _pending(ticket) == []

    def test_a_remote_that_still_fails_keeps_its_budget(self) -> None:
        ticket = self._after_an_unreadable_remote(913)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(live_remote, "run_with_status", FlakyRemote(failures=99))
            _outcomes()

        ticket.refresh_from_db()
        assert ticket.extra[recovery.RECOVERY_KEY]["remote"]["retries"] == 3


class TestAPushRecordsWhatItsVettingRetried(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def test_a_note_the_vetting_wrote_while_the_push_landed_is_kept_in_the_job_record_and_the_report(self) -> None:
        ticket = stranded(self.slot, 907, Ticket.State.REVIEW_REQUESTED)
        sweep()
        note = f"{NOTE_PREFIX}the dry run of this push failed with exit 124 (try 1 of 3); trying again in 3s"

        def push_that_retried(**kwargs: object) -> PushOutcome:
            return replace(push_branch(**kwargs), detail=f"{note}\nTo origin\n")

        with patch.object(push_job, "push_branch", push_that_retried):
            run_worker()
        recorded = _outcomes()[ticket.pk]

        [job] = push_jobs()
        [push] = pushes_of(job)
        assert (push["landed"], push["notes"]) == (True, note.removeprefix(NOTE_PREFIX))
        assert f"recorded on the way: {push['notes']}" in recorded.reason
