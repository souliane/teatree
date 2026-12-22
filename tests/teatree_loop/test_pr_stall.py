"""One stalled PR's refused repair is that PR's answer; the repair of every other stalled PR goes on."""

import datetime as dt
from dataclasses import replace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.fix_round_decision import round_bound
from teatree.core.models import DeferredQuestion, PullRequest, RedMrFixAttempt, Task, Ticket
from teatree.core.review.pr_inventory import OpenPrRow
from teatree.loop.pr_stall import repair_stalled_prs, stall_marker
from tests.factories import PullRequestFactory, planned_ticket

_ISSUES = "https://gitlab.com/acme/widgets/-/issues/"
_MRS = "https://gitlab.com/acme/widgets/-/merge_requests/"


def _row(number: int) -> OpenPrRow:
    return OpenPrRow(
        ref=f"acme/widgets!{number}",
        url=f"{_MRS}{number}",
        age="2 d",
        next_task="Fix review findings",
        started=True,
        stall="Fix review findings",
        head_sha="a" * 40,
        decision="my_pr.findings_to_fix",
    )


def _owner(number: int, *, planned: bool = True, state: str = PullRequest.State.OPEN) -> Ticket:
    create = planned_ticket if planned else Ticket.objects.create
    ticket = create(issue_url=f"{_ISSUES}{number}", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED)
    PullRequestFactory(ticket=ticket, url=f"{_MRS}{number}", repo="acme/widgets", iid=str(number), state=state)
    return ticket


class TestARefusedRepairStopsNoOtherRepair(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.loop.fix_dispatch._live_head", return_value="a" * 40))

    def test_a_ticket_under_a_recorded_wait_answers_for_its_own_pr_and_the_next_pr_is_repaired(self) -> None:
        waiting, healthy = _owner(1), _owner(2)
        waiting.record_wait("the owner asked to wait", until=timezone.now() + dt.timedelta(hours=2), set_by="owner")

        refused, repaired = repair_stalled_prs([_row(1), _row(2)])

        (task,) = Task.objects.filter(ticket=healthy)
        assert repaired.action == f"queued TODO-{task.pk} debugging"
        assert refused.action.startswith(f"unresolved: ticket {waiting.pk} waits until")
        assert not Task.objects.filter(ticket=waiting).exists()
        assert not RedMrFixAttempt.objects.filter(pr_url=f"{_MRS}1").exists()
        assert DeferredQuestion.objects.filter(dedupe_marker=stall_marker(f"{_MRS}1", refused.cause)).count() == 1

    def test_a_reopened_merge_request_whose_row_settled_takes_its_round_beside_the_next_one(self) -> None:
        reopened = _owner(3, planned=False, state=PullRequest.State.CLOSED)
        healthy = _owner(4)

        first, second = repair_stalled_prs([_row(3), _row(4)])

        assert [task.phase for task in Task.objects.filter(ticket=reopened)] == ["debugging"]
        assert first.action.startswith("queued TODO-")
        assert second.action == f"queued TODO-{Task.objects.get(ticket=healthy).pk} debugging"

    def test_a_merge_request_past_the_findings_round_bound_records_one_question_and_starts_nothing(self) -> None:
        ticket = _owner(5)
        for note in range(1, round_bound() + 1):
            RedMrFixAttempt.claim_activity(pr_url=f"{_MRS}5", head_sha=f"{note:040x}", note_id=note)

        first, again = repair_stalled_prs([_row(5)])[0], repair_stalled_prs([_row(5)])[0]

        assert first.action.startswith("unresolved: ")
        assert "until the head moves" in first.action
        assert again.action == first.action
        assert not Task.objects.filter(ticket=ticket).exists()
        assert DeferredQuestion.objects.filter(dedupe_marker=stall_marker(f"{_MRS}5", first.cause)).count() == 1

    def test_a_moved_head_leaves_both_kinds_of_repair_available(self) -> None:
        findings, conflict = _owner(6), _owner(7)
        rows = [_row(6), replace(_row(7), decision="flag_conflict", stall="Resolve merge conflict")]

        with patch("teatree.loop.fix_dispatch._live_head", return_value="b" * 40):
            deferred = repair_stalled_prs(rows)

        assert all(result.action.startswith("waits: the head moved") for result in deferred)
        assert not Task.objects.filter(ticket__in=[findings, conflict]).exists()
        assert not RedMrFixAttempt.objects.filter(pr_url__in=[row.url for row in rows]).exists()

        repaired = repair_stalled_prs(rows)

        assert all(result.action.startswith("queued TODO-") for result in repaired)
        assert Task.objects.filter(ticket__in=[findings, conflict]).count() == 2
