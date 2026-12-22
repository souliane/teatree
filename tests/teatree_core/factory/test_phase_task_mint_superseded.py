"""A ticket is superseded by one predicate: no live pull request of its own, and a closed, landed or duplicate scope."""

from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import patch

import pytest

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.modelkit.gate_registry import get_resolver, register_resolver
from teatree.core.models import PullRequest, Task, Ticket
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict
from tests._issue_forge import record_closing_verdict
from tests._row_lock import assert_no_row_locked
from tests.factories import planned_ticket

_State = Ticket.State
_ISSUE = "https://gitlab.example.com/acme/product/-/issues/{n}"
_MR = "https://gitlab.example.com/acme/product/-/merge_requests/{n}"


def _pull_request(ticket: Ticket, n: int, *, state: str = PullRequest.State.OPEN) -> str:
    url = _MR.format(n=n)
    PullRequest.objects.create(ticket=ticket, overlay="test", url=url, repo="acme/product", iid=str(n), state=state)
    return url


def _author(n: int, state: str, *, issue_url: str | None = None) -> Ticket:
    return planned_ticket(overlay="test", state=state, issue_url=_ISSUE.format(n=n) if issue_url is None else issue_url)


def _merged_with_a_live_pull_request() -> Ticket:
    ticket = _author(1046, _State.MERGED)
    _pull_request(ticket, 3159, state=PullRequest.State.MERGED)
    _pull_request(ticket, 147)
    return ticket


def _opened_with_a_live_pull_request() -> Ticket:
    ticket = _author(1047, _State.PR_OPENED)
    _pull_request(ticket, 148)
    return ticket


def _pointing_at_another_tickets_pull_request() -> Ticket:
    owner = _author(1046, _State.PR_OPENED)
    return _author(963, _State.PLAN_RECORDED, issue_url=_pull_request(owner, 147).replace("acme", "Acme"))


def _self_improve_fix_already_on_main() -> Ticket:
    ticket = _author(0, _State.PLAN_RECORDED, issue_url="")
    record_closing_verdict(ticket, WantedVerdict(verdict="ALREADY_DONE", reason="the fix is already on main"))
    return ticket


def _closed_issue(*, live_pull_request: bool) -> Callable[[], Ticket]:
    def build() -> Ticket:
        ticket = _author(1200, _State.PLAN_RECORDED)
        record_verdict(ticket, WantedVerdict(verdict="SUPERSEDED", reason="the issue is closed"))
        if live_pull_request:
            _pull_request(ticket, 1201)
        return ticket

    return build


@dataclass(frozen=True, slots=True)
class Case:
    build: Callable[[], Ticket]
    refusal: str = ""


CASES = {
    "merged_ticket_with_a_live_pull_request_is_coded": Case(_merged_with_a_live_pull_request),
    "pr_opened_ticket_with_a_live_pull_request_is_coded": Case(_opened_with_a_live_pull_request),
    "ticket_on_another_tickets_pull_request_is_a_duplicate": Case(
        _pointing_at_another_tickets_pull_request, refusal="duplicate of ticket {owner}"
    ),
    "self_improve_fix_already_on_main_is_refused": Case(_self_improve_fix_already_on_main, refusal="ALREADY_DONE"),
    "closed_issue_without_a_live_pull_request_is_refused": Case(
        _closed_issue(live_pull_request=False), refusal="SUPERSEDED"
    ),
    "closed_issue_with_a_live_pull_request_of_its_own_is_coded": Case(_closed_issue(live_pull_request=True)),
}


def _mint_coding(ticket: Ticket) -> Task:
    return create_phase_task(ticket, phase="coding", agent_id="coding", reason="address the review")


@pytest.mark.django_db
class TestOneSupersededPredicate:
    @pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
    def test_coding_is_minted_unless_the_ticket_is_superseded(self, case: Case) -> None:
        with patch("teatree.core.task_dispatch.admit_waiting_tasks"):
            ticket = case.build()
            owner = (
                PullRequest.objects.filter(url__iexact=ticket.issue_url)
                .exclude(ticket=ticket)
                .values_list("ticket", flat=True)
            )

            if not case.refusal:
                assert _mint_coding(ticket).status == Task.Status.PENDING
                return
            with pytest.raises(TaskMintRefusedError, match=case.refusal.format(owner=owner.first())):
                _mint_coding(ticket)
        assert not Task.objects.filter(ticket=ticket).exists()


@pytest.mark.django_db(transaction=True)
class TestTheDoneRecheckBeforeTheLock:
    def test_a_done_tickets_default_branch_recheck_reads_no_forge_under_the_ticket_lock(self) -> None:
        ticket = _author(1300, _State.PLAN_RECORDED)
        Ticket.objects.filter(pk=ticket.pk).update(repos=["acme/product"])
        ticket.refresh_from_db()
        done = WantedVerdict(
            verdict="ALREADY_DONE", reason="on main", proof_repositories=("acme/product",), default_branch_proof=True
        )
        record_verdict(ticket, done)
        rechecks: list[int] = []

        def still_delivered(checked: Ticket) -> bool:
            assert_no_row_locked(Ticket._meta.db_table)
            rechecks.append(checked.pk)
            return True

        previous = get_resolver("current_default_delivery")
        register_resolver("current_default_delivery", still_delivered)
        try:
            with patch("teatree.core.task_dispatch.admit_waiting_tasks"), pytest.raises(TaskMintRefusedError):
                _mint_coding(ticket)
        finally:
            register_resolver("current_default_delivery", previous)

        assert rechecks
        assert not Task.objects.filter(ticket=ticket).exists()
