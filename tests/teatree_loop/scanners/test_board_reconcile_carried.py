"""Rule H — a ticket whose only merge requests are closed settles when a merged one carries its head."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.core.backend_protocols import PrMergeState
from teatree.core.evidence.forge_content import CarrierMerge, PrCarriers
from teatree.core.gates.issue_coverage import holds_on_issue
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.loop.scanners import board_reconcile_carried
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.board_reconcile_report import BoardAction, BoardReconcileReport
from tests.teatree_loop._board_reconcile_overlays import rule_f_inert

State = Ticket.State
_MR = "https://gitlab.com/acme/app/-/merge_requests/{iid}"
_CARRIER = _MR.format(iid=146)
_MERGED_SHA = "1a1a1a1a" + "0" * 32
_CARRIED = PrCarriers((CarrierMerge(url=_CARRIER, merged_sha=_MERGED_SHA, merged_at="2026-11-07T09:57:00Z"),))


class _Forge:
    """The code-host boundary: what carries each closed head, and which merge requests the forge calls merged."""

    def __init__(self, answer: PrCarriers | Exception, *, confirms_carrier: bool = True) -> None:
        self.answer = answer
        self.confirms_carrier = confirms_carrier
        self.carrier_reads: list[str] = []

    def for_ref(self, ref: object) -> SimpleNamespace:
        url = _MR.format(iid=ref.pr_id)

        def fetch_pr_carriers(*, slug: str, pr_id: int) -> PrCarriers:
            self.carrier_reads.append(url)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        def pr_merge_state() -> PrMergeState:
            merged = url == _CARRIER and self.confirms_carrier
            return PrMergeState(state="MERGED" if merged else "CLOSED", merge_commit_oid=_MERGED_SHA if merged else "")

        return SimpleNamespace(
            backend=SimpleNamespace(fetch_pr_carriers=fetch_pr_carriers), pr_merge_state=pr_merge_state
        )


def _ticket(
    n: int,
    *row_states: str,
    state: str = State.REVIEW_REQUESTED,
    role: str = Ticket.Role.AUTHOR,
    extra: dict[str, object] | None = None,
) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        state=state,
        role=role,
        issue_url=f"https://gitlab.com/acme/app/-/work_items/{n}",
        extra=extra or {},
    )
    for offset, row_state in enumerate(row_states):
        iid = n * 100 + 41 + offset
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=_MR.format(iid=iid), repo="acme/app", iid=str(iid), state=row_state
        )
    return ticket


def _run(forge: _Forge, *, dry_run: bool = False) -> BoardReconcileReport:
    with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", side_effect=forge.for_ref), rule_f_inert():
        return reconcile_board(dry_run=dry_run)


class _ClosedIssueHost:
    def get_issue(self, issue_url: str) -> dict[str, str]:
        return {"state": "closed", "state_reason": "not_planned"}


def _run_with_every_issue_closed(forge: _Forge, **reconcile: int) -> BoardReconcileReport:
    overlay = SimpleNamespace(is_issue_done=lambda issue: issue["state"] == "closed")
    with (
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", side_effect=forge.for_ref),
        patch("teatree.core.overlay_loader.get_all_overlays", return_value={"t3-teatree": overlay}),
        patch("teatree.backends.issue_reads.get_code_host_for_url", return_value=_ClosedIssueHost()),
    ):
        return reconcile_board(**reconcile)


def _carried(report: BoardReconcileReport) -> list[tuple[int, str, str]]:
    return [(t.ticket_id, t.action, t.reason) for t in report.transitions if t.reason.startswith("carried by")]


def _outcome_after_each_of_two_runs(ticket: Ticket, forge: _Forge) -> list[tuple[str, tuple[object, ...], bool]]:
    outcomes = []
    for _ in range(2):
        report = _run(forge)
        ticket.refresh_from_db()
        outcomes.append((ticket.state, report.transitions, "carried_by" in ticket.extra))
    return outcomes


@pytest.mark.django_db
class TestACarriedTicketSettles:
    def test_a_closed_only_ticket_whose_head_a_merged_request_carries_reaches_merged_with_the_carrier_as_evidence(
        self,
    ) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED)
        assert holds_on_issue(ticket)
        forge = _Forge(_CARRIED)

        report = _run(forge)
        again = _run(forge)

        ticket.refresh_from_db()
        assert ticket.state == State.MERGED
        assert ticket.extra["carried_by"] == _CARRIER
        assert ticket.extra["forge_merge_evidence"] == {
            "slug": "acme/app",
            "pr_id": 146,
            "merged_sha": _MERGED_SHA,
            "host": "gitlab.com",
        }
        assert _carried(report) == [(ticket.pk, BoardAction.ADVANCED_MERGED, f"carried by {_CARRIER}")]
        assert forge.carrier_reads == [_MR.format(iid=141)]
        assert again.transitions == ()
        assert ticket.context.count(f"settled: work carried by {_CARRIER}") == 1

    def test_a_carried_pre_ship_ticket_whose_issue_closed_is_settled_and_not_retired_as_never_shipped(self) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED, state=State.WORK_STARTED)

        _run_with_every_issue_closed(_Forge(_CARRIED))

        ticket.refresh_from_db()
        assert (ticket.state in Ticket.merged_states(), ticket.extra["carried_by"]) == (True, _CARRIER)

    def test_a_pending_planning_task_is_retired_as_superseded_once_the_ticket_is_settled(self) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED, state=State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        plan = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.PENDING)

        _run(_Forge(_CARRIED))

        ticket.refresh_from_db()
        plan.refresh_from_db()
        assert (ticket.state, plan.status, plan.failure_kind) == (
            State.MERGED,
            Task.Status.FAILED,
            FailureKind.SUPERSEDED,
        )

    def test_a_carrier_the_forge_cannot_confirm_refuses_and_leaves_the_ticket_where_it_is(self) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED)

        report = _run(_Forge(_CARRIED, confirms_carrier=False))

        ticket.refresh_from_db()
        assert ticket.state == State.REVIEW_REQUESTED
        assert [t.action for t in report.transitions] == [BoardAction.REFUSED]
        assert KnownIssue.objects.filter(kind="board_merge_refused").count() == 1

    def test_a_dry_run_plans_the_move_and_writes_nothing(self) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED)

        report = _run(_Forge(_CARRIED), dry_run=True)

        ticket.refresh_from_db()
        assert ticket.state == State.REVIEW_REQUESTED
        assert (ticket.extra, ticket.context) == ({}, "")
        planned = [t for t in report.transitions if not t.applied]
        assert [(t.to_state, t.reason) for t in planned] == [(State.MERGED, f"carried by {_CARRIER}")]

    def test_a_ticket_reopened_over_the_carrier_stays_put(self) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED, extra={"reopened_over_pr_urls": [_CARRIER]})

        report = _run(_Forge(_CARRIED))

        ticket.refresh_from_db()
        assert (ticket.state, report.transitions) == (State.REVIEW_REQUESTED, ())

    def test_a_ticket_with_several_closed_requests_asks_about_the_newest_ones_head(self) -> None:
        _ticket(1, PullRequest.State.CLOSED, PullRequest.State.CLOSED)
        forge = _Forge(PrCarriers())

        _run(forge)

        assert forge.carrier_reads == [_MR.format(iid=142)]


@pytest.mark.django_db
class TestANotCarriedTicketStays:
    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(PrCarriers(), id="no_carrier"),
            pytest.param(PrCarriers(unreadable="forge down"), id="unreadable"),
            pytest.param(RuntimeError("boom"), id="read_raised"),
        ],
    )
    def test_the_state_is_unchanged_across_two_runs_and_only_an_answered_read_stamps_the_queue(
        self, answer: PrCarriers | Exception
    ) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED)

        outcomes = _outcome_after_each_of_two_runs(ticket, _Forge(answer))

        assert outcomes == [(State.REVIEW_REQUESTED, (), False)] * 2
        assert ("carried_checked_at" in ticket.extra) is isinstance(answer, PrCarriers)

    def test_an_unreadable_answer_is_logged_with_its_cause(self, caplog: pytest.LogCaptureFixture) -> None:
        ticket = _ticket(1, PullRequest.State.CLOSED)

        _run(_Forge(PrCarriers(unreadable="forge down")))

        assert f"carriers of ticket {ticket.pk}: forge down" in caplog.text

    def test_a_closed_row_with_no_merge_request_address_is_stamped_and_nothing_is_read_across_two_runs(self) -> None:
        ticket = _ticket(1)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://example.com/not-a-merge-request",
            repo="acme/app",
            iid="1",
            state=PullRequest.State.CLOSED,
        )
        forge = _Forge(_CARRIED)

        outcomes = _outcome_after_each_of_two_runs(ticket, forge)

        assert outcomes == [(State.REVIEW_REQUESTED, (), False)] * 2
        assert (forge.carrier_reads, "carried_checked_at" in ticket.extra) == ([], True)

    @pytest.mark.parametrize(
        "row_states",
        [
            pytest.param((PullRequest.State.CLOSED, PullRequest.State.OPEN), id="a_live_row"),
            pytest.param((PullRequest.State.CLOSED, PullRequest.State.MERGED), id="a_merged_row"),
        ],
    )
    def test_a_ticket_with_a_live_or_merged_row_is_never_read(self, row_states: tuple[str, ...]) -> None:
        _ticket(1, *row_states)
        forge = _Forge(_CARRIED)

        _run(forge)

        assert forge.carrier_reads == []

    @pytest.mark.parametrize(
        ("state", "role"),
        [
            pytest.param(State.RETRO_RECORDED, Ticket.Role.AUTHOR, id="past_merged"),
            pytest.param(State.IGNORED, Ticket.Role.AUTHOR, id="ignored"),
            pytest.param(State.REVIEW_REQUESTED, Ticket.Role.REVIEWER, id="reviewer"),
        ],
    )
    def test_a_finished_or_reviewer_ticket_is_never_read(self, state: str, role: str) -> None:
        _ticket(1, PullRequest.State.CLOSED, state=state, role=role)
        forge = _Forge(_CARRIED)

        _run(forge)

        assert forge.carrier_reads == []


@pytest.mark.django_db
class TestTheQueueRotates:
    def test_a_run_reads_at_most_the_cap_and_the_next_run_starts_with_what_was_not_read(self) -> None:
        for n in (1, 2, 3):
            _ticket(n, PullRequest.State.CLOSED)
        first, second = _Forge(PrCarriers()), _Forge(PrCarriers())

        with patch.object(board_reconcile_carried, "CARRIED_INSPECTION_CAP", 2):
            _run(first)
            _run(second)

        assert first.carrier_reads == [_MR.format(iid=141), _MR.format(iid=241)]
        assert second.carrier_reads == [_MR.format(iid=341), _MR.format(iid=141)]


@pytest.mark.django_db
class TestRuleHSharesTheProbeBudget:
    def test_its_reads_come_out_of_the_budget_the_later_rules_share_and_are_counted(self) -> None:
        _ticket(1, PullRequest.State.CLOSED)
        for n in (2, 3, 4, 5):
            _ticket(n, state=State.WORK_STARTED)

        report = _run_with_every_issue_closed(_Forge(_CARRIED), probe_budget=4)

        assert report.probes == 4
