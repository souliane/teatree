import datetime as dt
from unittest.mock import patch

from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import CriticVerdict, DeferredQuestion, MergeClear, PullRequest, Session, Task, Ticket
from teatree.loop.self_improve.detectors.forgotten_merge import ForgottenMergeDetector
from teatree.ops.models import CriticItemWaiver
from tests._merge_chain_fixtures import merge_verdict, planned_ticket

_SLUG = "example-group/tooling/billingapi"
_OWNER = "alex.doe"
_NOW = dt.datetime(2026, 10, 25, 7, 0, tzinfo=dt.UTC)
_ISSUED = _NOW - dt.timedelta(hours=2)
_STALE_VERDICT = _NOW - dt.timedelta(hours=1)
_RECENT_VERDICT = _NOW - dt.timedelta(minutes=10)
_MINUTE = dt.timedelta(minutes=1)
_FAIL = {"test_value": "FAIL: tests/t.py::test_x REDUNDANT", "cleanliness": "FAIL: x.py:3"}
_PASS = {"test_value": "tests/t.py::test_x", "cleanliness": "x.py:3"}
_HELD = {"fix_round_pending", "verdict_just_recorded", "owner_asked", "ticket_named_by_the_pull_request"}
_REPORTED = {
    "refused_and_unhandled",
    "fix_round_failed",
    "every_failing_item_waived",
    "verdict_passes",
    "failing_only_at_an_older_head",
    "no_ticket_resolves",
}


class TestAClearTheMergeCriticRefusedIsNotAForgottenMerge(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("django.utils.timezone.now", return_value=_NOW))
        self.cases: dict[int, str] = {}
        self._refused_and_a_fix_round_is_pending()
        self._refused_a_moment_ago()
        self._refused_and_only_the_pull_request_names_the_ticket()
        self._refused_and_the_owner_is_asked()
        self._refused_and_nobody_is_handling_it()
        self._refused_and_the_fix_round_failed()
        self._refused_but_every_failing_item_is_waived()
        self._passed()
        self._refused_only_at_an_older_head()
        self._clear("no_ticket_resolves", None, head="e" * 40)

    def test_a_refusal_being_handled_is_not_reported(self) -> None:
        assert self._reported() & _HELD == set()

    def test_everything_else_is_still_reported(self) -> None:
        assert self._reported() >= _REPORTED

    def _reported(self) -> set[str]:
        scan = ForgottenMergeDetector(read_state=lambda _url: PrOpenState.OPEN).detect_checked()
        assert scan.complete
        return {self.cases[report.payload["pr_id"]] for report in scan.reports}

    def _clear(self, name: str, ticket: Ticket | None, *, head: str = "") -> str:
        pr_id = len(self.cases) + 1
        self.cases[pr_id] = name
        reviewed_sha = head or f"{pr_id:040x}"
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=pr_id,
            slug=_SLUG,
            host_kind="gitlab",
            reviewed_sha=reviewed_sha,
            reviewer_identity="cold-reviewer-independent",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        MergeClear.objects.filter(pk=clear.pk).update(issued_at=_ISSUED)
        return reviewed_sha

    def _judge(self, ticket: Ticket, head: str, at: dt.datetime, items: dict[str, str]) -> None:
        verdict = merge_verdict(ticket, head, **items)
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=at)

    def _task(self, ticket: Ticket, phase: str, status: Task.Status, at: dt.datetime) -> None:
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        task = Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)
        Task.objects.filter(pk=task.pk).update(created_at=at)

    def _ask(self, ticket: Ticket, round_number: int, **state: dt.datetime) -> None:
        question = DeferredQuestion.record(
            "Waive the test value check on every merge request of this ticket?",
            dedupe_marker=f"critic-rounds:{ticket.pk}:test_value:{round_number}",
        )
        DeferredQuestion.objects.filter(pk=question.pk).update(**state)

    def _refused_and_a_fix_round_is_pending(self) -> None:
        ticket = planned_ticket()
        head = self._clear("fix_round_pending", ticket)
        self._judge(ticket, head, _STALE_VERDICT, _FAIL)
        self._task(ticket, "coding", Task.Status.PENDING, _STALE_VERDICT + 5 * _MINUTE)

    def _refused_and_only_the_pull_request_names_the_ticket(self) -> None:
        ticket = planned_ticket()
        head = self._clear("ticket_named_by_the_pull_request", None)
        pr_id = max(self.cases)
        url = f"https://gitlab.com/{_SLUG}/-/merge_requests/{pr_id}"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=url, repo=_SLUG, iid=str(pr_id))
        self._judge(ticket, head, _STALE_VERDICT, _FAIL)
        self._task(ticket, "coding", Task.Status.PENDING, _STALE_VERDICT + 5 * _MINUTE)

    def _refused_a_moment_ago(self) -> None:
        ticket = planned_ticket()
        head = self._clear("verdict_just_recorded", ticket)
        self._judge(ticket, head, _RECENT_VERDICT, _FAIL)

    def _refused_and_the_owner_is_asked(self) -> None:
        ticket = planned_ticket()
        head = self._clear("owner_asked", ticket)
        self._judge(ticket, head, _STALE_VERDICT, _FAIL)
        self._ask(ticket, 1)

    def _refused_and_nobody_is_handling_it(self) -> None:
        ticket = planned_ticket()
        head = self._clear("refused_and_unhandled", ticket)
        self._task(ticket, "coding", Task.Status.COMPLETED, _STALE_VERDICT - 5 * _MINUTE)
        self._judge(ticket, head, _STALE_VERDICT, _FAIL)
        self._task(ticket, "reviewing", Task.Status.PENDING, _STALE_VERDICT + 5 * _MINUTE)
        self._ask(ticket, 1, answered_at=_STALE_VERDICT + 5 * _MINUTE)
        self._ask(ticket, 2, dismissed_at=_STALE_VERDICT + 5 * _MINUTE)

    def _refused_and_the_fix_round_failed(self) -> None:
        ticket = planned_ticket()
        head = self._clear("fix_round_failed", ticket)
        self._judge(ticket, head, _STALE_VERDICT, _FAIL)
        self._task(ticket, "coding", Task.Status.FAILED, _STALE_VERDICT + 5 * _MINUTE)

    def _refused_but_every_failing_item_is_waived(self) -> None:
        ticket = planned_ticket()
        head = self._clear("every_failing_item_waived", ticket)
        self._judge(ticket, head, _STALE_VERDICT, _FAIL)
        self._task(ticket, "coding", Task.Status.PENDING, _STALE_VERDICT + 5 * _MINUTE)
        for slug in _FAIL:
            CriticItemWaiver.grant(ticket=ticket, slug=slug, approved_by=_OWNER, why="two incidents pin these tests")

    def _passed(self) -> None:
        ticket = planned_ticket()
        head = self._clear("verdict_passes", ticket)
        self._judge(ticket, head, _STALE_VERDICT, _PASS)
        self._task(ticket, "coding", Task.Status.PENDING, _STALE_VERDICT + 5 * _MINUTE)

    def _refused_only_at_an_older_head(self) -> None:
        ticket = planned_ticket()
        self._clear("failing_only_at_an_older_head", ticket)
        self._judge(ticket, "d" * 40, _STALE_VERDICT, _FAIL)
        self._task(ticket, "coding", Task.Status.PENDING, _STALE_VERDICT + 5 * _MINUTE)
