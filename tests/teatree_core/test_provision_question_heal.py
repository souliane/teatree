import subprocess
from pathlib import Path

import pytest

from teatree.core.models import Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.provision.failure_question import provision_failure_marker, record_provision_failure_question
from teatree.loop.question_drain import drain_pending_questions

pytestmark = pytest.mark.django_db

_MOVED_ON = sorted(set(Ticket.State.values) - Ticket.EARLY_STATES)
_DETAIL = "refused before cutting a worktree"


def _ticket(state: str, *, repos: list[str] | None = None, pk: int | None = None) -> Ticket:
    return Ticket.objects.create(
        pk=pk, overlay="t3-teatree", repos=["example-factory"] if repos is None else repos, state=state
    )


def _asked(ticket: Ticket) -> DeferredQuestion:
    return record_provision_failure_question(ticket, _DETAIL)


def _resolver(question: DeferredQuestion) -> str:
    return DeferredQuestionAudit.objects.get(question=question).resolver_id


def _worktree_row(ticket: Ticket, repo: str, directory: Path) -> None:
    Worktree.objects.create(ticket=ticket, repo_path=repo, branch="x", extra={"worktree_path": str(directory)})


def _checkout(ticket: Ticket, repo: str, directory: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(directory)], check=True)
    _worktree_row(ticket, repo, directory)


class TestProvisionQuestionHeal:
    @pytest.mark.parametrize("state", _MOVED_ON)
    def test_a_ticket_past_the_provisioning_hold_drains_its_question_without_a_checkout(self, state: str) -> None:
        question = _asked(_ticket(state))

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert not question.is_pending
        assert _resolver(question) == "provision_healed"
        assert f"has moved on to {state}" in question.dismissed_reason

    def test_a_ticket_past_the_provisioning_hold_with_no_repos_still_drains_its_question(self) -> None:
        question = _asked(_ticket(Ticket.State.TESTED, repos=[]))

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert _resolver(question) == "provision_healed"

    def test_a_ticket_past_the_hold_drains_its_question_whatever_its_worktree_rows_hold(self, tmp_path: Path) -> None:
        ticket = _ticket(Ticket.State.TESTED, repos=["example-factory", "billingapi"])
        question = _asked(ticket)
        _checkout(ticket, "example-factory", tmp_path / "example-factory")
        _worktree_row(ticket, "billingapi", tmp_path / "billingapi")

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert _resolver(question) == "provision_healed"
        assert "has moved on to tested" in question.dismissed_reason

    def test_a_question_drains_on_its_own_tickets_state_not_on_the_ticket_sharing_its_row_number(self) -> None:
        _ticket(Ticket.State.WORK_STARTED)
        question = _asked(_ticket(Ticket.State.TESTED, pk=9_000))

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert _resolver(question) == "provision_healed"
        assert "ticket 9000 has moved on to tested" in question.dismissed_reason

    @pytest.mark.parametrize("state", sorted(Ticket.EARLY_STATES))
    def test_a_ticket_still_held_at_provisioning_keeps_its_question(self, state: str) -> None:
        question = _asked(_ticket(state))

        assert drain_pending_questions().drained == 0

        question.refresh_from_db()
        assert question.is_pending

    def test_a_ticket_that_does_not_exist_keeps_its_question(self) -> None:
        question = DeferredQuestion.record(_DETAIL, dedupe_marker=provision_failure_marker(987654))

        assert drain_pending_questions().drained == 0

        question.refresh_from_db()
        assert question.is_pending

    def test_a_held_ticket_whose_every_repo_has_a_live_checkout_still_drains(self, tmp_path: Path) -> None:
        ticket = _ticket(Ticket.State.WORK_STARTED)
        question = _asked(ticket)
        _checkout(ticket, "example-factory", tmp_path / "example-factory")

        assert drain_pending_questions().drained == 1

        question.refresh_from_db()
        assert not question.is_pending
        assert _resolver(question) == "provision_healed"
        assert "live checkout for every repo (example-factory)" in question.dismissed_reason

    def test_a_ticket_moved_back_to_the_hold_is_asked_again_after_its_question_drained(self) -> None:
        ticket = _ticket(Ticket.State.TESTED)
        first = _asked(ticket)
        drain_pending_questions()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.WORK_STARTED)

        again = _asked(ticket)

        assert again.pk != first.pk
        assert again.is_pending
