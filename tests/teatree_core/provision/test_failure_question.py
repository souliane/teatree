"""The provision-failure question: its marker, its no-repos retry budget, its text, its heal proof."""

import datetime as dt
import tempfile
from pathlib import Path

from django.test import TestCase

from teatree.core.models import Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.provision.failure_question import (
    PROVISION_RETRY_DELAYS,
    provision_failure_marker,
    provision_failures_healed,
    provision_retry_delay,
    record_provision_failure_question,
)
from tests._git_repo import make_git_repo


def _ticket(*, repos: list[str], issue_url: str = "https://example.com/issues/7") -> Ticket:
    return Ticket.objects.create(overlay="test", issue_url=issue_url, repos=repos, state=Ticket.State.WORK_STARTED)


def _checkout(ticket: Ticket, repo: str, path: Path | str) -> Worktree:
    return Worktree.objects.create(ticket=ticket, repo_path=repo, branch="7-x", extra={"worktree_path": str(path)})


def test_the_marker_names_the_ticket_pk() -> None:
    assert provision_failure_marker(42) == "provision-failure:42"


def test_the_retry_budget_widens_and_ends() -> None:
    assert [provision_retry_delay(i) for i in range(len(PROVISION_RETRY_DELAYS))] == list(PROVISION_RETRY_DELAYS)
    assert list(PROVISION_RETRY_DELAYS) == sorted(PROVISION_RETRY_DELAYS)
    assert provision_retry_delay(len(PROVISION_RETRY_DELAYS)) is None
    assert sum(PROVISION_RETRY_DELAYS, dt.timedelta()) < dt.timedelta(hours=24)


def test_a_negative_attempt_has_no_delay() -> None:
    assert provision_retry_delay(-1) is None


class TestQuestionText(TestCase):
    def test_a_ticket_with_repos_keeps_the_existing_text(self) -> None:
        ticket = _ticket(repos=["backend"])

        question = record_provision_failure_question(ticket, "failed to create worktrees for: backend")

        assert question.question == (
            "Provision failed on https://example.com/issues/7 (overlay test): failed to create worktrees for: "
            "backend. Every repo must provision before planning starts, so the ticket holds at STARTED until this "
            "one does. Retry checkout creation from the venue that owns the worktrees "
            "(`t3 test workspace ticket https://example.com/issues/7`)?"
        )

    def test_work_in_flight_is_not_told_it_holds_at_started(self) -> None:
        ticket = _ticket(repos=["backend"])

        question = record_provision_failure_question(
            ticket, "no clone of backend", retry="`ticket_add_repos`", work_in_flight=True
        )

        assert question.question == (
            "Provision failed on https://example.com/issues/7 (overlay test): no clone of backend. Its work already "
            "runs, but it has no checkout of this repo until it provisions. Retry checkout creation from the venue "
            "that owns the worktrees (`ticket_add_repos`)?"
        )

    def test_a_repeat_failure_returns_the_pending_row(self) -> None:
        ticket = _ticket(repos=["backend"])

        first = record_provision_failure_question(ticket, "failed to create worktrees for: backend")
        second = record_provision_failure_question(ticket, "failed to create worktrees for: backend")

        assert first.pk == second.pk


class TestHealProof(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _live(self, name: str) -> Path:
        return make_git_repo(self.root / name)

    def _asked(self, ticket: Ticket) -> DeferredQuestion:
        return record_provision_failure_question(ticket, "failed to create worktrees")

    def test_every_repo_live_heals_the_question(self) -> None:
        ticket = _ticket(repos=["backend", "frontend"])
        question = self._asked(ticket)
        _checkout(ticket, "backend", self._live("backend"))
        _checkout(ticket, "frontend", self._live("frontend"))

        healed = provision_failures_healed([question])

        assert set(healed) == {question.pk}
        assert "backend, frontend" in healed[question.pk]

    def test_a_question_for_work_in_flight_is_healed_when_the_ticket_has_finished(self) -> None:
        ticket = _ticket(repos=["backend"])
        question = record_provision_failure_question(ticket, "no clone of backend", work_in_flight=True)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)

        assert set(provision_failures_healed([question])) == {question.pk}

    def test_one_repo_short_keeps_the_question(self) -> None:
        ticket = _ticket(repos=["backend", "frontend"])
        question = self._asked(ticket)
        _checkout(ticket, "backend", self._live("backend"))

        assert provision_failures_healed([question]) == {}

    def test_a_ticket_still_without_repos_keeps_the_question(self) -> None:
        question = self._asked(_ticket(repos=[]))

        assert provision_failures_healed([question]) == {}

    def test_an_empty_recorded_path_keeps_the_question(self) -> None:
        ticket = _ticket(repos=["backend"])
        question = self._asked(ticket)
        _checkout(ticket, "backend", "")

        assert provision_failures_healed([question]) == {}

    def test_a_recorded_path_whose_checkout_vanished_keeps_the_question(self) -> None:
        # The provisioner keeps a reused row's stale path when re-provisioning it fails,
        # so a row alone is a claim, not a checkout.
        ticket = _ticket(repos=["backend"])
        question = self._asked(ticket)
        _checkout(ticket, "backend", self.root / "gone")

        assert provision_failures_healed([question]) == {}

    def test_a_deleted_ticket_keeps_the_question(self) -> None:
        ticket = _ticket(repos=["backend"])
        question = self._asked(ticket)
        _checkout(ticket, "backend", self._live("backend"))
        Ticket.objects.filter(pk=ticket.pk).delete()

        assert provision_failures_healed([question]) == {}

    def test_another_marker_is_never_healed(self) -> None:
        ticket = _ticket(repos=["backend"])
        _checkout(ticket, "backend", self._live("backend"))
        other = DeferredQuestion.record("Intake held", dedupe_marker=f"attachment-hold:{ticket.pk}")
        near_miss = DeferredQuestion.record("Near miss", dedupe_marker=f"provision-failure:{ticket.pk}x")

        assert provision_failures_healed([other, near_miss]) == {}
