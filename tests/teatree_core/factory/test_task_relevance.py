"""An open task is relevant only while its ticket's state still calls for its phase and no newer twin is open."""

from collections.abc import Callable
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.task_relevance import held_ticket_ids, irrelevance_reason, relevant_q
from teatree.core.factory.task_retirement import retire_if_irrelevant
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models import CriticVerdict, PullRequest, Session, Task, Ticket
from teatree.core.models.review_checkout import gate_review_reason
from teatree.core.models.rubric_planning_rows import PLANNING_HOLD_MARKER
from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests._expedite_kit import due_today
from tests.factories import TicketFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review
from tests.teatree_core.factory._active_phase_fixture import allow_legacy_active_duplicates

_State = Ticket.State


def _insert(ticket: Ticket, phase: str, *, status: str = Task.Status.PENDING, reason: str = "") -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status, execution_reason=reason)


def _ticket(state: str, *, role: str = Ticket.Role.AUTHOR) -> Ticket:
    return TicketFactory(role=role, state=state)


class FinishedTicketTests(TestCase):
    def test_coding_and_testing_on_a_finished_ticket_are_superseded(self) -> None:
        for state in (_State.MERGED, _State.DELIVERED, _State.IGNORED):
            for phase in ("coding", "testing"):
                with self.subTest(state=state, phase=phase):
                    reason = irrelevance_reason(_insert(_ticket(state), phase))

                    assert reason is not None
                    assert reason.startswith(SUPERSEDED_PREFIX)
                    assert state in reason

    def test_a_fix_or_e2e_task_on_a_ticket_whose_merge_requests_all_merged_is_superseded(self) -> None:
        for state in (_State.MERGED, _State.RETRO_RECORDED, _State.DELIVERED):
            for phase in ("debugging", "e2e"):
                with self.subTest(state=state, phase=phase):
                    reason = irrelevance_reason(_insert(_ticket(state), phase))

                    assert reason is not None
                    assert reason.startswith(SUPERSEDED_PREFIX)

    def test_a_fix_round_on_a_finished_ticket_with_an_open_merge_request_is_kept(self) -> None:
        ticket = _ticket(_State.IGNORED)
        PullRequest.objects.create(
            ticket=ticket, url="https://gitlab.com/org/repo/-/merge_requests/9", repo="org/repo", iid="9"
        )

        assert irrelevance_reason(_insert(ticket, "debugging")) is None

    def test_a_claimed_task_on_a_finished_ticket_is_judged_too(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.MERGED), "testing", status=Task.Status.CLAIMED)) is not None

    def test_a_finished_task_is_never_judged(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.MERGED), "testing", status=Task.Status.COMPLETED)) is None


class UnknownPhaseTests(TestCase):
    def test_a_phase_the_table_does_not_know_is_kept_in_every_state(self) -> None:
        for state in _State.values:
            for role in Ticket.Role.values:
                with self.subTest(state=state, role=role):
                    assert irrelevance_reason(_insert(_ticket(state, role=role), "escalation_composing")) is None


class ReviewerTicketTests(TestCase):
    def test_a_reviewer_re_review_on_review_delivered_is_kept(self) -> None:
        ticket = _ticket(_State.REVIEW_DELIVERED, role=Ticket.Role.REVIEWER)

        assert irrelevance_reason(_insert(ticket, "reviewing")) is None

    def test_an_author_reviewing_task_on_review_delivered_is_superseded(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.REVIEW_DELIVERED), "reviewing")) is not None


class ShippedUnmergedTests(TestCase):
    def test_testing_and_planning_past_their_phase_are_superseded(self) -> None:
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
            for phase in ("testing", "planning"):
                with self.subTest(state=state, phase=phase):
                    reason = irrelevance_reason(_insert(_ticket(state), phase))

                    assert reason is not None
                    assert f"past the {phase} phase" in reason

    def test_shipping_is_kept_while_the_pr_is_opened(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.PR_OPENED), "shipping")) is None
        assert irrelevance_reason(_insert(_ticket(_State.REVIEW_REQUESTED), "shipping")) is not None

    def test_pre_ship_states_keep_every_phase(self) -> None:
        for state in (_State.WORK_STARTED, _State.PLAN_RECORDED):
            for phase in ("planning", "coding", "testing", "reviewing", "shipping"):
                with self.subTest(state=state, phase=phase):
                    assert irrelevance_reason(_insert(_ticket(state), phase)) is None

    def test_built_states_keep_every_phase_but_planning(self) -> None:
        for state in (_State.CODED, _State.TESTED, _State.SELF_REVIEWED):
            for phase in ("coding", "testing", "reviewing", "shipping"):
                with self.subTest(state=state, phase=phase):
                    assert irrelevance_reason(_insert(_ticket(state), phase)) is None

    def test_planning_on_a_built_ticket_is_superseded_with_the_phase_it_is_past(self) -> None:
        for state in (_State.CODED, _State.TESTED, _State.SELF_REVIEWED):
            with self.subTest(state=state):
                reason = irrelevance_reason(_insert(_ticket(state), "planning", reason="Plan the work"))

                assert reason is not None
                assert f"the ticket is {state}, past the planning phase" in reason

    def test_a_planning_hold_is_kept_on_a_built_ticket(self) -> None:
        for state in (_State.CODED, _State.TESTED, _State.SELF_REVIEWED):
            with self.subTest(state=state):
                assert irrelevance_reason(_insert(_ticket(state), "planning", reason=_PLANNING_HOLD_REASON)) is None

    def test_coding_on_review_requested_is_kept_while_the_self_review_holds(self) -> None:
        ticket = author_ticket(state=_State.REVIEW_REQUESTED)
        completed_self_review(ticket, "hold")

        assert irrelevance_reason(_insert(ticket, "coding")) is None

    def test_coding_on_review_requested_without_a_hold_is_superseded(self) -> None:
        ticket = author_ticket(state=_State.REVIEW_REQUESTED)
        completed_self_review(ticket, "merge_safe")

        assert irrelevance_reason(_insert(ticket, "coding")) is not None

    def test_coding_on_review_requested_is_kept_while_the_merge_critic_failed_the_newest_head(self) -> None:
        ticket = author_ticket(state=_State.REVIEW_REQUESTED)
        _merge_critic(ticket, "fail")

        assert irrelevance_reason(_insert(ticket, "coding")) is None

    def test_coding_on_review_requested_is_superseded_once_the_merge_critic_passed_the_newest_head(self) -> None:
        ticket = author_ticket(state=_State.REVIEW_REQUESTED)
        _merge_critic(ticket, "pass")

        assert irrelevance_reason(_insert(ticket, "coding")) is not None


def _grading_review(ticket: Ticket) -> Task:
    task = _insert(ticket, "reviewing")
    task.execution_reason = f"rubric-grading:acme/product#7@{'a' * 40}:0123456789abcdef\nGrade every criterion."
    task.save(update_fields=["execution_reason"])
    return task


class RubricGradingReviewTests(TestCase):
    def test_a_grading_review_is_kept_on_a_shipped_unmerged_ticket(self) -> None:
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
            with self.subTest(state=state):
                assert irrelevance_reason(_grading_review(_ticket(state))) is None

    def test_an_ordinary_reviewing_task_on_review_requested_is_still_superseded(self) -> None:
        reason = irrelevance_reason(_insert(_ticket(_State.REVIEW_REQUESTED), "reviewing"))

        assert reason is not None
        assert "past the reviewing phase" in reason

    def test_a_grading_review_on_a_finished_ticket_is_superseded(self) -> None:
        assert irrelevance_reason(_grading_review(_ticket(_State.MERGED))) is not None


_GATE_REASON = gate_review_reason("ab" * 20, "")


class GateQueuedReviewTests(TestCase):
    """A review the self-review gate queued for one head of an open MR runs past tested: its note depends on it."""

    def test_it_is_kept_claimable_and_survives_the_walk_on_an_open_mr(self) -> None:
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
            with self.subTest(state=state):
                task = _insert(_ticket(state), "reviewing", reason=_GATE_REASON)

                assert irrelevance_reason(task) is None
                assert retire_if_irrelevant(task, at="test walk") is False
                task.claim(claimed_by="worker-1")
                task.refresh_from_db()
                assert task.status == Task.Status.CLAIMED

    def test_a_review_the_gate_did_not_queue_is_still_superseded_on_an_open_mr(self) -> None:
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
            with self.subTest(state=state):
                assert irrelevance_reason(_insert(_ticket(state), "reviewing", reason="Review the diff")) is not None

    def test_a_gate_queued_review_on_a_finished_ticket_is_superseded(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.MERGED), "reviewing", reason=_GATE_REASON)) is not None


_PLANNING_HOLD_REASON = f"{PLANNING_HOLD_MARKER} head={'ab' * 20}\nAdd a measurement of the live system."


class PlanningHoldTests(TestCase):
    """The planning pass a planning-only HOLD asks for runs while the MR is open, and only then."""

    def test_it_is_kept_on_a_shipped_unmerged_ticket(self) -> None:
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
            with self.subTest(state=state):
                assert irrelevance_reason(_insert(_ticket(state), "planning", reason=_PLANNING_HOLD_REASON)) is None

    def test_an_ordinary_planning_task_on_an_open_mr_is_still_superseded(self) -> None:
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
            with self.subTest(state=state):
                assert irrelevance_reason(_insert(_ticket(state), "planning", reason="Plan the work")) is not None

    def test_it_is_superseded_on_a_finished_ticket(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.MERGED), "planning", reason=_PLANNING_HOLD_REASON)) is not None


def _merge_critic(ticket: Ticket, status: str) -> CriticVerdict:
    item = {"slug": "test_value", "status": status, "citation": "tests/t.py:1"}
    return CriticVerdict.record_from_envelope(
        ticket=ticket,
        transition="merge",
        head_sha="c0ffee" * 6 + "1234",
        envelope={"grader_identity": "critic", "items": [item]},
    )


def _open_mr(ticket: Ticket, *, state: str = PullRequest.State.OPEN) -> None:
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://example.com/a/b/-/merge_requests/{ticket.pk}",
        repo="a/b",
        iid=str(ticket.pk),
        state=state,
    )


class E2eWaitsForTheMergeRequestTests(TestCase):
    def test_a_pending_e2e_on_a_tested_ticket_with_no_merge_request_is_superseded_naming_the_shipping_step(
        self,
    ) -> None:
        reason = irrelevance_reason(_insert(_ticket(_State.TESTED), "e2e"))

        assert reason is not None
        assert reason.startswith(SUPERSEDED_PREFIX)
        assert "open the merge request first: the shipping step" in reason

    def test_an_e2e_is_kept_while_the_ticket_has_an_open_merge_request(self) -> None:
        ticket = _ticket(_State.TESTED)
        _open_mr(ticket)

        assert irrelevance_reason(_insert(ticket, "e2e")) is None

    def test_a_merged_merge_request_is_not_one_the_evidence_can_go_on(self) -> None:
        ticket = _ticket(_State.TESTED)
        _open_mr(ticket, state=PullRequest.State.MERGED)

        assert irrelevance_reason(_insert(ticket, "e2e")) is not None

    def test_an_e2e_after_the_merge_request_opened_is_kept(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.PR_OPENED), "e2e")) is None

    def test_the_self_review_that_precedes_shipping_is_kept_with_no_merge_request(self) -> None:
        ticket = _ticket(_State.TESTED)

        assert irrelevance_reason(_insert(ticket, "reviewing")) is None
        assert irrelevance_reason(_insert(_ticket(_State.TESTED), "reviewing", reason=_GATE_REASON)) is None

    def test_a_reviewer_ticket_keeps_its_e2e(self) -> None:
        assert irrelevance_reason(_insert(_ticket(_State.TESTED, role=Ticket.Role.REVIEWER), "e2e")) is None

    def test_an_e2e_minted_on_a_started_ticket_with_an_open_merge_request_is_kept(self) -> None:
        ticket = _ticket(_State.WORK_STARTED)
        _open_mr(ticket)

        assert irrelevance_reason(_insert(ticket, "e2e")) is None


class NewerSiblingTests(TestCase):
    def test_review_and_reviewing_are_one_phase_and_the_older_row_is_superseded(self) -> None:
        allow_legacy_active_duplicates()
        ticket = _ticket(_State.TESTED)
        older = _insert(ticket, "review")
        newer = _insert(ticket, "reviewing")

        reason = irrelevance_reason(older)

        assert reason == f"{SUPERSEDED_PREFIX}task {newer.pk} is the newer open reviewing task of this ticket"
        assert irrelevance_reason(newer) is None

    def test_a_finished_twin_does_not_supersede(self) -> None:
        ticket = _ticket(_State.TESTED)
        open_row = _insert(ticket, "testing")
        _insert(ticket, "testing", status=Task.Status.FAILED)

        assert irrelevance_reason(open_row) is None

    def test_two_slack_requests_on_the_standing_conversation_row_are_never_twins(self) -> None:
        ticket = _standing_row()
        earlier = _insert(ticket, "answering")
        later = _insert(ticket, "answering")

        assert irrelevance_reason(earlier) is None
        assert irrelevance_reason(later) is None
        assert set(Task.objects.filter(relevant_q())) >= {earlier, later}


def _standing_row() -> Ticket:
    anchor = standing_conversation_anchor(overlay="t3-acme", phase="answering", requester="U1")
    return TicketFactory(issue_url=anchor, state=_State.NOT_STARTED)


def _standing_twins() -> list[Task]:
    standing, own = _standing_row(), _ticket(_State.TESTED)
    standing_turns = [_insert(standing, "answering"), _insert(standing, "answering")]
    allow_legacy_active_duplicates()
    return [*standing_turns, _insert(own, "answering"), _insert(own, "answering")]


def _every_state_and_role() -> list[Task]:
    rows: list[Task] = []
    for state in _State.values:
        for role in Ticket.Role.values:
            ticket = _ticket(state, role=role)
            rows.extend(_insert(ticket, phase) for phase in ("planning", "coding", "testing", "reviewing", "shipping"))
            rows.extend((_insert(ticket, "debugging"), _insert(ticket, "testing", status=Task.Status.COMPLETED)))
    return rows


def _e2e_rows() -> list[Task]:
    waiting, open_mr = _ticket(_State.TESTED), _ticket(_State.TESTED)
    _open_mr(open_mr)
    settled = _ticket(_State.TESTED)
    _open_mr(settled, state=PullRequest.State.CLOSED)
    return [
        _insert(waiting, "e2e"),
        _insert(open_mr, "e2e"),
        _insert(settled, "e2e"),
        _insert(_ticket(_State.PR_OPENED), "e2e"),
        _insert(_ticket(_State.TESTED, role=Ticket.Role.REVIEWER), "e2e"),
        _insert(_ticket(_State.TESTED), "e2e", status=Task.Status.COMPLETED),
    ]


def _twins() -> list[Task]:
    ticket = _ticket(_State.TESTED)
    return [_insert(ticket, "review"), _insert(ticket, "reviewing"), _insert(ticket, "Odd"), _insert(ticket, "Odd")]


def _gate_reviews() -> list[Task]:
    rows: list[Task] = []
    for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED, _State.MERGED):
        ticket = _ticket(state)
        rows.extend((_insert(ticket, "reviewing", reason=_GATE_REASON), _insert(_ticket(state), "review")))
    return rows


def _reviews_on_their_own_merge_request() -> list[Task]:
    rows: list[Task] = []
    for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED):
        keyed = _ticket(state)
        Ticket.objects.filter(pk=keyed.pk).update(issue_url=_pull_request_url(keyed))
        keyed.refresh_from_db()
        rows.extend((_insert(keyed, "reviewing"), _insert(_ticket(state), "reviewing")))
    return rows


def _self_review_holds() -> list[Task]:
    held = author_ticket(state=_State.REVIEW_REQUESTED)
    completed_self_review(held, "hold")
    cleared = author_ticket(state=_State.PR_OPENED, issue_url="https://github.com/souliane/teatree/issues/5077")
    completed_self_review(cleared, "merge_safe")
    critic_failed = author_ticket(
        state=_State.REVIEW_REQUESTED, issue_url="https://github.com/souliane/teatree/issues/5078"
    )
    _merge_critic(critic_failed, "fail")
    return [_insert(held, "coding"), _insert(cleared, "coding"), _insert(critic_failed, "coding")]


def _grading_reviews() -> list[Task]:
    rows = [_grading_review(_ticket(state)) for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED, _State.MERGED)]
    return [*rows, _insert(_ticket(_State.REVIEW_REQUESTED), "reviewing")]


def _planning_holds() -> list[Task]:
    rows = [
        _insert(_ticket(state), "planning", reason=_PLANNING_HOLD_REASON)
        for state in (_State.PR_OPENED, _State.REVIEW_REQUESTED, _State.MERGED)
    ]
    return [*rows, _insert(_ticket(_State.REVIEW_REQUESTED), "planning", reason="Plan the work")]


def _pull_request_url(ticket: Ticket, *, state: str = PullRequest.State.OPEN) -> str:
    _open_mr(ticket, state=state)
    return PullRequest.objects.filter(ticket=ticket).latest("pk").url


def _superseded_rows() -> list[Task]:
    merged, opened, bare = _ticket(_State.MERGED), _ticket(_State.PR_OPENED), _ticket(_State.PR_OPENED)
    _open_mr(merged)
    _open_mr(opened)
    author_copy = TicketFactory(state=_State.PLAN_RECORDED, issue_url=_pull_request_url(_ticket(_State.PR_OPENED)))
    reviewer_copy = TicketFactory(
        role=Ticket.Role.REVIEWER, state=_State.NOT_STARTED, issue_url=_pull_request_url(_ticket(_State.PR_OPENED))
    )
    judged, judged_live, expedited = (_ticket(_State.PLAN_RECORDED) for _ in "abc")
    for ticket in (judged, judged_live, expedited):
        record_verdict(ticket, WantedVerdict(verdict="SUPERSEDED", reason="the issue is closed"))
    _open_mr(judged_live)
    expedited.merge_extra(set_keys=due_today())
    return [
        _insert(merged, "coding"),
        _insert(merged, "testing"),
        _insert(opened, "coding"),
        _insert(opened, "testing"),
        _insert(bare, "coding"),
        _insert(author_copy, "coding"),
        _insert(reviewer_copy, "reviewing"),
        _insert(reviewer_copy, "coding"),
        _insert(judged, "coding"),
        _insert(judged, "answering"),
        _insert(judged_live, "coding"),
        _insert(expedited, "coding"),
    ]


@pytest.mark.django_db
class TestQueryAgreesWithTheRowRule:
    def test_periodic_freshness_agrees_for_waiting_seated_and_nonperiodic_rows(self) -> None:
        now = timezone.now()
        cases = (
            ("backlog_sweep", 25, Task.Status.PENDING, None, False),
            ("docs_refresh", 23, Task.Status.PENDING, None, True),
            ("architectural_review", 24, Task.Status.PENDING, None, False),
            ("backlog_sweep", 25, Task.Status.PENDING, now - timedelta(minutes=4), True),
            ("backlog_sweep", 25, Task.Status.PENDING, now - timedelta(minutes=5), False),
            ("backlog_sweep", 25, Task.Status.CLAIMED, None, True),
            ("backlog_sweep", 25, Task.Status.COMPLETED, None, True),
            ("reviewing", 72, Task.Status.PENDING, None, True),
            ("coding", 72, Task.Status.PENDING, None, True),
            ("escalation_composing", 72, Task.Status.PENDING, None, True),
        )
        with patch("teatree.core.task_dispatch.admit_waiting_tasks"), patch.object(timezone, "now", return_value=now):
            for phase, hours, status, admitted_at, kept in cases:
                role = Ticket.Role.REVIEWER if phase == "reviewing" else Ticket.Role.AUTHOR
                row = _insert(_ticket(_State.NOT_STARTED, role=role), phase, status=status)
                Task.objects.filter(pk=row.pk).update(created_at=now - timedelta(hours=hours), admitted_at=admitted_at)
                row.refresh_from_db()
                reason = irrelevance_reason(row)
                assert (reason is None) is kept
                assert reason is None or reason.startswith(SUPERSEDED_PREFIX)
                assert Task.objects.filter(pk=row.pk).filter(relevant_q()).exists() is kept

    @pytest.mark.parametrize(
        "build",
        [
            _every_state_and_role,
            _e2e_rows,
            _twins,
            _self_review_holds,
            _standing_twins,
            _grading_reviews,
            _gate_reviews,
            _reviews_on_their_own_merge_request,
            _planning_holds,
            _superseded_rows,
        ],
        ids=lambda build: build.__name__,
    )
    def test_the_query_and_the_row_rule_select_the_same_rows(self, build: Callable[[], list[Task]]) -> None:
        if build is _twins:
            allow_legacy_active_duplicates()
        with patch("teatree.core.task_dispatch.admit_waiting_tasks"):  # the admission walk would retire rows mid-build
            rows = build()

        by_query = set(
            Task.objects.filter(pk__in=[row.pk for row in rows]).filter(relevant_q(held_ticket_ids=held_ticket_ids()))
        )
        by_row = {row for row in rows if irrelevance_reason(row) is None}

        assert by_query == by_row
        assert set() != by_row != set(rows)
