"""The board holds a merge that leaves an issue item out (rules A and B) and unsettles what already settled (rule G).

Only the forge boundary is stubbed: the GitLab transport that answers a merge request's body and the
GitLab client's issue read. The FSM, the planning tasks and the rotation stamp are real.
"""

import contextlib
import threading
from collections.abc import Callable, Generator
from time import monotonic
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.backends.gitlab import client as gitlab_client
from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import MergeClear, Task, Ticket
from teatree.loop.scanners import board_reconcile
from teatree.loop.scanners import board_reconcile_issue_close as issue_close
from teatree.loop.scanners import board_reconcile_issue_reopen as issue_reopen
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.board_reconcile_partial_merge import SETTLED_INSPECTION_CAP, settled_remainder_transitions
from teatree.loop.scanners.board_reconcile_reads import APPLY_MARGIN_SECONDS
from teatree.loop.scanners.board_reconcile_report import BoardAction, BoardTransition
from teatree.loop.scanners.scan_deadline import scanner_deadline
from tests._gitlab_merge_stub import patch_gitlab
from tests.teatree_core.merge.partial_merge_helpers import PrBodiesClient, merged_pr, merged_ticket

_FIRST = "The first thing works"
_SECOND = "The second thing works"
_ISSUE = {"state": "open", "body": f"## Acceptance\n- {_FIRST}\n- {_SECOND}\n"}
_LEAVES_SECOND_OUT = f"Part of #4242\n\nDelivered:\n- {_FIRST}\n"
_DELIVERS_BOTH = f"Part of #4242\n\nDelivered:\n- {_FIRST}\n- {_SECOND}\n"
_TWO_LEAVING_THE_SECOND_OUT = {"859": _LEAVES_SECOND_OUT, "860": _LEAVES_SECOND_OUT.replace("4242", "4243")}


def _ticket(issue: int, pr: int, state: str) -> Ticket:
    ticket = merged_ticket(issue, pr)
    MergeClear.objects.filter(pr_id=pr).update(ticket=ticket)
    Ticket.objects.filter(pk=ticket.pk).update(state=state)
    ticket.refresh_from_db()
    return ticket


def _rule_g(*, dry_run: bool = False) -> list[BoardTransition]:
    transitions, _ = settled_remainder_transitions(
        overlay="", dry_run=dry_run, probe_budget=150, already_moved=frozenset()
    )
    return transitions


def _answers_only_while_the_other_read_is_in_flight() -> Callable[[str], dict[str, str]]:
    """An issue read that returns only once a second read is in flight, so a serial caller never gets its answer."""
    both_in_flight = threading.Barrier(2, timeout=5)

    def issue(_url: str) -> dict[str, str]:
        both_in_flight.wait()
        return _ISSUE

    return issue


def _planning(ticket: Ticket) -> list[Task]:
    return list(Task.objects.filter(ticket=ticket, phase="planning", status=Task.Status.PENDING))


@contextlib.contextmanager
def _forge(
    bodies: dict[str, str],
    issue: Callable[[str], dict[str, str]] | Exception | None = None,
    *,
    closed_by: dict[int, int] | None = None,
) -> Generator[None]:
    answer = issue or (lambda _url: _ISSUE)
    with (
        patch_gitlab(PrBodiesClient(bodies, closed_by=closed_by)),
        patch.object(
            gitlab_client.GitLabCodeHost,
            "get_issue",
            side_effect=issue if isinstance(issue, Exception) else answer,
        ),
        patch.object(board_reconcile, "pr_open_state", lambda _url: PrOpenState.UNKNOWN),
    ):
        yield


class TestRuleAHoldsOnTheIssue(TestCase):
    def test_a_merged_pull_request_that_leaves_an_item_out_holds_the_ticket_and_plans_the_item(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)

        with _forge({"859": _LEAVES_SECOND_OUT}):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        (task,) = _planning(ticket)
        assert _SECOND in task.execution_reason
        (row,) = report.transitions
        assert (row.action, row.applied, row.to_state) == (
            BoardAction.HELD_FOR_REMAINDER,
            True,
            Ticket.State.WORK_STARTED,
        )

    def test_a_merged_pull_request_that_quotes_every_item_settles_the_ticket(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)

        with _forge({"859": _DELIVERS_BOTH}):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert [row.action for row in report.transitions] == [BoardAction.ADVANCED_MERGED]
        assert _planning(ticket) == []

    def test_a_dry_run_reports_the_hold_and_changes_nothing(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)

        with _forge({"859": _LEAVES_SECOND_OUT}):
            report = reconcile_board(dry_run=True)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert _planning(ticket) == []
        (row,) = report.transitions
        assert (row.action, row.applied) == (BoardAction.HELD_FOR_REMAINDER, False)

    def test_a_forge_that_does_not_answer_is_a_refused_row_and_the_ticket_stays(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)

        with _forge({"859": _DELIVERS_BOTH}, issue=RuntimeError("forge down")):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        (row,) = report.refused
        assert row.error == "issue unreadable on the forge"

    def test_the_per_tick_pass_without_forge_probes_makes_no_forge_call_and_does_not_settle(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)
        client, get_issue = MagicMock(), MagicMock()

        with (
            patch_gitlab(client),
            patch.object(gitlab_client.GitLabCodeHost, "get_issue", get_issue),
        ):
            report = reconcile_board(probe_forge=False)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert report.transitions == ()
        assert client.mock_calls == []
        get_issue.assert_not_called()

    def test_the_merged_pull_request_reads_overlap(self) -> None:
        tickets = [_ticket(4242, 859, Ticket.State.REVIEW_REQUESTED), _ticket(4243, 860, Ticket.State.REVIEW_REQUESTED)]

        with _forge(_TWO_LEAVING_THE_SECOND_OUT, issue=_answers_only_while_the_other_read_is_in_flight()):
            report = reconcile_board()

        assert {row.ticket_id for row in report.applied} == {ticket.pk for ticket in tickets}
        assert {Ticket.objects.get(pk=ticket.pk).state for ticket in tickets} == {Ticket.State.WORK_STARTED}

    def test_a_deadline_too_near_to_apply_leaves_the_merge_unread_and_the_ticket_where_it_is(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)

        with _forge({"859": _LEAVES_SECOND_OUT}), scanner_deadline(monotonic() + APPLY_MARGIN_SECONDS - 1):
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert (report.transitions, report.probes) == ((), 0)

    def test_each_issue_linked_judgement_spends_one_probe_of_the_budget(self) -> None:
        first = _ticket(4242, 859, Ticket.State.REVIEW_REQUESTED)
        second = _ticket(4243, 860, Ticket.State.REVIEW_REQUESTED)

        with _forge({"859": _DELIVERS_BOTH, "860": _DELIVERS_BOTH.replace("4242", "4243")}):
            report = reconcile_board(probe_budget=1)

        states = {Ticket.objects.get(pk=ticket.pk).state for ticket in (first, second)}
        assert states == {Ticket.State.MERGED, Ticket.State.REVIEW_REQUESTED}
        assert report.probes == 1


class TestRuleGUnsettlesTheBacklog(TestCase):
    def test_a_settled_ticket_whose_last_merge_left_an_item_out_goes_back_to_planning_once(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with _forge({"859": _LEAVES_SECOND_OUT}):
            first = reconcile_board()
            second = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        (task,) = _planning(ticket)
        assert _SECOND in task.execution_reason
        assert [(row.action, row.applied) for row in first.transitions] == [(BoardAction.HELD_FOR_REMAINDER, True)]
        assert second.transitions == ()

    def test_a_held_remainder_settles_when_the_pull_request_that_closes_it_merges(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with _forge({"859": _LEAVES_SECOND_OUT}):
            reconcile_board()
            still_held = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert still_held.transitions == ()
        (plan,) = _planning(ticket)

        merged_pr(ticket, 860, minutes_ago=1)
        with _forge({"859": _LEAVES_SECOND_OUT, "860": "Closes #4242\n"}, closed_by={4242: 860}):
            closing = reconcile_board()
            quiet = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert [(row.action, row.applied) for row in closing.transitions] == [(BoardAction.ADVANCED_MERGED, True)]
        plan.refresh_from_db()
        assert (plan.status, plan.failure_kind) == (Task.Status.FAILED, FailureKind.SUPERSEDED)
        assert _planning(ticket) == []
        assert quiet.transitions == ()

    def test_tickets_that_need_no_unsettling_stay_where_they_are(self) -> None:
        closed = _ticket(4301, 901, Ticket.State.MERGED)
        closing = _ticket(4302, 902, Ticket.State.RETRO_RECORDED)
        umbrella = _ticket(4303, 903, Ticket.State.MERGED)
        delivered = _ticket(4304, 904, Ticket.State.DELIVERED)
        no_issue = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.MERGED, issue_url="")
        reviewer = _ticket(4305, 905, Ticket.State.MERGED)
        Ticket.objects.filter(pk=reviewer.pk).update(role=Ticket.Role.REVIEWER)

        def issue(url: str) -> dict[str, str]:
            if url.endswith("4301"):
                return {"state": "closed", "body": _ISSUE["body"]}
            if url.endswith("4303"):
                return {"state": "open", "body": f"# Never close this issue\n\n{_ISSUE['body']}"}
            return _ISSUE

        bodies = {
            "901": "Part of #4301\n",
            "902": "Closes #4302\n",
            "903": "Part of #4303\n",
            "904": "Part of #4304\n",
            "905": "Part of #4305\n",
        }
        with _forge(bodies, issue=issue, closed_by={4302: 902}):
            transitions = _rule_g()

        untouched = {
            ticket.pk: Ticket.objects.get(pk=ticket.pk).state
            for ticket in (closed, closing, umbrella, delivered, no_issue, reviewer)
        }
        assert untouched == {
            closed.pk: Ticket.State.MERGED,
            closing.pk: Ticket.State.RETRO_RECORDED,
            umbrella.pk: Ticket.State.MERGED,
            delivered.pk: Ticket.State.DELIVERED,
            no_issue.pk: Ticket.State.MERGED,
            reviewer.pk: Ticket.State.MERGED,
        }
        assert transitions == []

    def test_a_settled_ticket_with_no_merged_pull_request_on_record_is_not_inspected_and_costs_no_probe(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.MERGED,
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4242",
        )

        with _forge({}):
            transitions, probes = settled_remainder_transitions(
                overlay="", dry_run=False, probe_budget=150, already_moved=frozenset()
            )

        ticket.refresh_from_db()
        assert (transitions, probes) == ([], 0)
        assert "settled_checked_at" not in ticket.extra

    def test_a_settled_ticket_the_forge_cannot_read_is_a_refused_row_and_stays_settled(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with _forge({"859": _LEAVES_SECOND_OUT}, issue=RuntimeError("forge down")):
            (row,) = _rule_g()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert (row.action, row.error) == (BoardAction.REFUSED, "issue unreadable on the forge")

    def test_a_dry_run_lists_the_candidate_and_stamps_nothing(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with _forge({"859": _LEAVES_SECOND_OUT}):
            transitions = _rule_g(dry_run=True)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert "settled_checked_at" not in ticket.extra
        assert [(row.action, row.applied) for row in transitions] == [(BoardAction.HELD_FOR_REMAINDER, False)]

    def test_the_per_tick_pass_without_forge_probes_leaves_settled_tickets_alone(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with _forge({"859": _LEAVES_SECOND_OUT}):
            reconcile_board(probe_forge=False)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED

    def test_rule_g_still_gets_probes_when_rules_e_and_f_candidates_exceed_the_budget(self) -> None:
        """Rules E and F run first and each has more candidates than the budget; neither may eat rule G's share."""
        for n in range(10):
            Ticket.objects.create(
                overlay="t3-teatree",
                state=Ticket.State.DELIVERED,
                issue_url=f"https://gitlab.com/souliane/teatree/-/issues/60{n}",
            )
            Ticket.objects.create(
                overlay="t3-teatree",
                state=Ticket.State.PLAN_RECORDED,
                issue_url=f"https://forge.invalid/org/repo/-/issues/61{n}",
            )
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with (
            _forge({"859": _LEAVES_SECOND_OUT}),
            patch.object(issue_reopen, "_reopened_issue_urls", side_effect=lambda tickets: (set(), len(tickets))),
            patch.object(issue_close, "_closed_issue_verdicts", side_effect=lambda tickets: ({}, len(tickets))),
        ):
            report = reconcile_board(probe_budget=10)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert [row.action for row in report.applied if row.ticket_id == ticket.pk] == [BoardAction.HELD_FOR_REMAINDER]

    def test_the_settled_reads_overlap(self) -> None:
        tickets = [_ticket(4242, 859, Ticket.State.MERGED), _ticket(4243, 860, Ticket.State.MERGED)]

        with _forge(_TWO_LEAVING_THE_SECOND_OUT, issue=_answers_only_while_the_other_read_is_in_flight()):
            transitions = _rule_g()

        assert {row.ticket_id for row in transitions if row.applied} == {ticket.pk for ticket in tickets}

    def test_a_deadline_too_near_to_apply_leaves_the_settled_ticket_unjudged_unstamped_and_unspent(self) -> None:
        ticket = _ticket(4242, 859, Ticket.State.MERGED)

        with _forge({"859": _LEAVES_SECOND_OUT}), scanner_deadline(monotonic() + APPLY_MARGIN_SECONDS - 1):
            transitions, probes = settled_remainder_transitions(
                overlay="", dry_run=False, probe_budget=150, already_moved=frozenset()
            )

        ticket.refresh_from_db()
        assert (transitions, probes) == ([], 0)
        assert ticket.state == Ticket.State.MERGED
        assert "settled_checked_at" not in ticket.extra

    def test_one_run_inspects_a_bounded_batch_and_the_next_run_starts_with_the_unchecked(self) -> None:
        total = SETTLED_INSPECTION_CAP + 5
        tickets = [_ticket(5000 + n, 7000 + n, Ticket.State.MERGED) for n in range(total)]
        bodies = {str(7000 + n): f"Closes #{5000 + n}\n" for n in range(total)}

        def checked() -> int:
            return sum("settled_checked_at" in Ticket.objects.get(pk=ticket.pk).extra for ticket in tickets)

        with _forge(bodies, closed_by={5000 + n: 7000 + n for n in range(total)}):
            _rule_g()
            after_first = checked()
            _rule_g()
            after_second = checked()

        assert (after_first, after_second) == (SETTLED_INSPECTION_CAP, total)
