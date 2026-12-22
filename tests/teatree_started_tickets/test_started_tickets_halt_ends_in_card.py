"""A halted ticket ends in one investigation, then one lasting admin's card, unless a forge read settles it."""

import ast
from contextlib import AbstractContextManager
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.backends.issue_close import IssueCloseVerdict
from teatree.brief_fencing.untrusted_text import fence
from teatree.core.backend_protocols import IssueOpenState
from teatree.core.merge.partial_merge import MergedPrReading
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.repeat_failure import TRIAGE_MARKER, record_repeat_failure
from teatree.started_tickets import asks, investigation, recovery
from teatree.started_tickets.evidence import Answer as ForgeAnswer
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets import _failed, _started
from tests.teatree_started_tickets.test_started_tickets_delivery import (
    _forge,
    _forge_recorded_the_merge,
    _merge_request,
)

_REFUSED = (
    "recording refused: the testing result records no passing run, so the ticket stays coded.\n"
    "What the result lacks:\n"
    "- no entry in tests_run and no positive tests_passed count\n"
    "Record each run of this change in tests_run as {name, passed: true|false}, and tests_passed and tests_failed "
    "as integer counts. The ticket advances only on a result with a passing run and no failed run or count, unless "
    "each failure is a named unit-test command a green verify-gates receipt covers at the tested head. Fix a "
    "failure this change causes on the branch before you record the result. A test that fails the same way on the "
    "base branch stays in tests_run as passed: false: run the same command at the merge base, record how it ended "
    "there as merge_base_passed and the commit as tested_heads.merge_base, and it goes to the reviewer. A test of "
    "this change that this slot cannot run "
    "stays in tests_run as passed: false. A browser spec this slot cannot run also carries a failure_kind of "
    "capability_missing. On a ticket whose change shows in the application it does not block testing, and the e2e "
    "task runs it."
)
_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME = _SRC / "teatree" / "started_tickets" / "ladder.py"
_UNREADABLE = MergedPrReading(unreadable="the merged body could not be read")


def _halt_cards(ticket: Ticket) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:halt:"))


def _investigations(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="debugging").exclude(execution_reason__startswith=TRIAGE_MARKER))


def _finish(task: Task) -> None:
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, result={"summary": "C. FILE"})
    Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)


def _refused_twice_then_triaged() -> Ticket:
    ticket = _started(1185, state=Ticket.State.CODED)
    testing = _failed(ticket, "testing", error=_REFUSED, hours_ago=1)
    record_repeat_failure(
        TaskAttempt.objects.create(task=testing, ended_at=timezone.now(), exit_code=1, error=_REFUSED)
    )
    [triage] = ticket.tasks.filter(phase="debugging", execution_reason__startswith=TRIAGE_MARKER)
    _finish(triage)
    return ticket


def _merged(ticket: Ticket) -> None:
    _merge_request(ticket, 8801, PullRequest.State.MERGED)
    _forge_recorded_the_merge(ticket, 8801)


class TestStartedTicketsHaltEndsInCard:
    @pytest.mark.django_db
    @pytest.mark.parametrize("issue", [IssueOpenState.OPEN, IssueOpenState.UNKNOWN], ids=["issue-open", "issue-unread"])
    def test_ticket_1185_halted_on_two_refused_recordings_is_investigated_once_then_asked_once_for_good(
        self, issue: IssueOpenState, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "teatree.started_tickets.delivery.issue_close_verdict",
            lambda _overlay, _url: IssueCloseVerdict(state=issue, reason=""),
        )
        ticket = _refused_twice_then_triaged()

        [planned] = [o.action for o in sweep(dry_run=True) if o.ticket == ticket.pk]
        [acted] = [o.action for o in sweep() if o.ticket == ticket.pk]
        ticket.refresh_from_db()
        [debugging] = _investigations(ticket)

        assert (planned.startswith("would investigate"), acted.startswith("investigating")) == (True, True)
        assert ticket.extra[investigation.INVESTIGATION_KEY]["task"] == debugging.pk
        assert _halt_cards(ticket) == []

        _finish(debugging)
        for _ in range(3):
            sweep()

        ticket.refresh_from_db()
        [card] = _halt_cards(ticket)
        assert card.is_pending
        assert len(_investigations(ticket)) == 1
        assert recovery.RECOVERY_KEY not in ticket.extra
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=f"factory-recovery:{ticket.pk}:").exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("number", "unread", "healed", "merged", "settled"),
        [
            pytest.param(
                8800,
                _forge(issue=IssueOpenState.CLOSED, branches=ForgeAnswer.UNKNOWN),
                _forge(issue=IssueOpenState.CLOSED),
                False,
                Ticket.State.IGNORED,
                id="closed-issue-unread-branches",
            ),
            pytest.param(
                8801, _forge(reading=_UNREADABLE), _forge(), True, Ticket.State.MERGED, id="merged-request-unread-merge"
            ),
        ],
    )
    def test_a_halt_whose_settlement_read_failed_waits_and_settles_once_the_read_succeeds(
        self,
        *,
        number: int,
        unread: AbstractContextManager[None],
        healed: AbstractContextManager[None],
        merged: bool,
        settled: str,
    ) -> None:
        ticket = _started(number, state=Ticket.State.CODED)
        if merged:
            _merged(ticket)
        _failed(ticket, "testing", hours_ago=0)
        _failed(ticket, "testing", hours_ago=0)

        with unread:
            [waited] = [o.action for o in sweep() if o.ticket == ticket.pk]
        assert "read again on the next tick" in waited
        assert (_investigations(ticket), _halt_cards(ticket)) == ([], [])

        with healed:
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == settled
        assert (_investigations(ticket), _halt_cards(ticket)) == ([], [])


def test_quoted_attempt_text_never_makes_a_halt_operational() -> None:
    stopped = "The factory ran a debugging task on testing after it stopped: recording refused."

    assert recovery.operational_cause(f"{stopped}\nLast error:\n{fence('last attempt error', _REFUSED)}") is None
    assert recovery.operational_cause("capability_missing: no eligible executor") == "capability"


def _references_to_owed(tree: ast.Module) -> list[int]:
    imported = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").endswith("investigation")
        and any(alias.name == "owed" for alias in node.names)
    ]
    attributes = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "owed"
        and isinstance(node.value, ast.Name)
        and "investigation" in node.value.id
    ]
    return imported + attributes


def test_whether_a_halt_is_investigated_is_decided_in_one_place_for_the_report_and_the_sweep() -> None:
    references = sorted(
        (path, line)
        for path in _SRC.rglob("*.py")
        for line in _references_to_owed(ast.parse(path.read_text(encoding="utf-8")))
    )
    [(path, _line)] = references

    assert path == _HOME
