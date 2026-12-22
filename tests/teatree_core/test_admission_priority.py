import datetime as dt
import subprocess
import sys
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core import agent_admission as gate_mod
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_priority import (
    ADMISSION_EXPEDITED_ALIAS,
    ADMISSION_LOOP_ALIAS,
    ADMISSION_ORDER,
    ADMISSION_ORDER_TEXT,
    ADMISSION_OWN_FIX_ALIAS,
    ADMISSION_OWNER_ALIAS,
    ADMISSION_SCORE_ALIAS,
    ADMISSION_STARTED_ALIAS,
    admission_claim_order,
    admission_priority_annotations,
)
from teatree.core.models import AutoReviewDispatch, PullRequest, RedMrFixAttempt, Session, Task, Ticket
from teatree.core.models.ticket_review_admission import ORIGIN_KEY, OWN
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.loop.own_mr_adoption import take_our_merge_request
from teatree.loops.registry import iter_loops
from tests._expedite_kit import due_today, expedite_rows
from tests._machine_probe import pinned_capacity_inputs
from tests._own_merge_request_scope import owners_listing, owners_merge_requests_in_scope
from tests.factories import record_test_plan


def _declared_loop_phases() -> list[str]:
    return sorted(phase for loop in iter_loops() for phase in loop.periodic_phases)


def test_queue_drain_imports_before_django_setup() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import teatree.loop.queue_drain"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def _task(*, phase: str, state: str = Ticket.State.NOT_STARTED, planned: bool = False) -> Task:
    url = f"https://x/{phase}/{Ticket.objects.count()}"
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url=url, overlay="acme", state=state)
    if planned:
        record_test_plan(ticket)
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)


def _score(task: Task) -> int:
    return getattr(Task.objects.annotate(**admission_priority_annotations()).get(pk=task.pk), ADMISSION_SCORE_ALIAS)


class TestAReplanOfAPlannedTicketIsContinuingWork(TestCase):
    def test_a_ticket_sent_back_to_its_start_keeps_its_place_among_continuing_work(self) -> None:
        replan = _task(phase="planning", state=Ticket.State.WORK_STARTED, planned=True)

        assert _score(replan) == _score(_task(phase="coding"))

    def test_a_reworked_ticket_is_replanned_before_newer_continuing_work(self) -> None:
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR, issue_url="https://x/reworked", overlay="acme", state=Ticket.State.CODED
        )
        record_test_plan(ticket)
        ticket.rework()
        ticket.save()
        replan = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
        _task(phase="coding")

        claimed = Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())

        assert ticket.state == Ticket.State.WORK_STARTED
        assert claimed is not None
        assert claimed.pk == replan.pk

    def test_a_replan_that_waited_a_day_keeps_its_lift_over_continuing_work(self) -> None:
        replan = _task(phase="planning", state=Ticket.State.WORK_STARTED, planned=True)
        Task.objects.filter(pk=replan.pk).update(created_at=timezone.now() - dt.timedelta(hours=30))

        assert _score(replan) > _score(_task(phase="coding"))

    def test_a_ticket_whose_only_planning_attempt_failed_is_still_a_new_ticket(self) -> None:
        retry = _task(phase="planning", state=Ticket.State.WORK_STARTED)
        Task.objects.create(ticket=retry.ticket, session=retry.session, phase="planning", status=Task.Status.FAILED)

        assert _score(retry) < _score(_task(phase="coding"))

    def test_scoping_a_ticket_with_no_plan_is_still_a_new_ticket(self) -> None:
        assert _score(_task(phase="scoping", state=Ticket.State.SCOPED)) < _score(_task(phase="coding"))


class TestLoopLaneWorkRanksFirst(TestCase):
    def setUp(self) -> None:
        measured = patch.object(
            gate_mod,
            "read_capacity",
            return_value=Decision(8, "headroom", 8, hold=False, inputs=pinned_capacity_inputs()),
        )
        measured.start()
        self.addCleanup(measured.stop)

    def _review(self, role: str) -> Task:
        ticket = Ticket.objects.create(role=role, issue_url=f"https://x/review/{role}", overlay="acme")
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

    def _first(self) -> Task:
        claimed = Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())
        assert claimed is not None
        return claimed

    def _expedited_coding(self) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR, issue_url="https://x/expedited", overlay="acme", extra=due_today()
        )
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def test_the_claim_takes_a_colleagues_review_ahead_of_an_expedited_coding_task(self) -> None:
        self._expedited_coding()
        review = self._review(Ticket.Role.REVIEWER)

        claimed = Task.objects.claim_next_pending(
            claimed_by="test", extra_filter=Task.dispatchable_q(), ordering=admission_claim_order()
        )

        assert claimed is not None
        assert claimed.pk == review.pk

    def test_every_periodic_loop_phase_is_claimed_ahead_of_an_expedited_coding_task(self) -> None:
        for phase in _declared_loop_phases():
            with self.subTest(phase=phase):
                Ticket.objects.all().delete()
                self._expedited_coding()
                loop_task = _task(phase=phase)

                assert self._first().pk == loop_task.pk

    def test_a_review_of_an_own_merge_request_is_claimed_ahead_of_an_expedited_coding_task(self) -> None:
        self._expedited_coding()
        own = self._review(Ticket.Role.REVIEWER)
        Ticket.objects.filter(pk=own.ticket_id).update(extra={ORIGIN_KEY: OWN})

        assert self._first().pk == own.pk

    def test_a_review_armed_on_our_taken_merge_requests_author_ticket_is_claimed_ahead_of_expedited_coding(
        self,
    ) -> None:
        self._expedited_coding()
        url = "https://gitlab.com/acme/widgets/-/merge_requests/7"
        with owners_merge_requests_in_scope("acme/widgets"):
            taken = take_our_merge_request(
                url, raw=owners_listing(branch="owner/widgets", head="d" * 40), head="d" * 40
            )
        assert taken is not None
        # An overlay this instance does not register starts no admission walk when the review row is saved.
        Ticket.objects.filter(pk=taken.pk).update(overlay="acme")
        armed = AutoReviewDispatch.enqueue(slug="acme/widgets", pr_id=7, head_sha="d" * 40, pr_url=url)

        assert armed is not None
        assert armed.task is not None
        assert armed.task.ticket_id == taken.pk
        assert self._first().pk == armed.task.pk

    def test_a_colleagues_review_is_claimed_ahead_of_an_expedited_review_of_an_own_merge_request(self) -> None:
        own_ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            issue_url="https://x/own",
            overlay="acme",
            extra={ORIGIN_KEY: OWN, **due_today()},
        )
        Task.objects.create(ticket=own_ticket, session=Session.objects.create(ticket=own_ticket), phase="reviewing")
        colleague = self._review(Ticket.Role.REVIEWER)

        assert self._first().pk == colleague.pk

    def test_four_colleague_reviews_are_claimed_ahead_of_expedited_own_reviews_older_and_newer_than_them(self) -> None:
        def own_review(phase: str) -> Task:
            ticket = Ticket.objects.create(
                role=Ticket.Role.REVIEWER,
                issue_url=f"https://x/own/{phase}",
                overlay="acme",
                extra={ORIGIN_KEY: OWN, **due_today()},
            )
            return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)

        def colleague_review(number: int) -> Task:
            ticket = Ticket.objects.create(
                role=Ticket.Role.REVIEWER, issue_url=f"https://x/colleague/{number}", overlay="acme"
            )
            return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

        older_own = own_review("reviewing")
        colleagues = [colleague_review(number) for number in range(4)]
        newer_own = own_review("critic_reviewing")

        claimed = [self._first().pk for _ in range(6)]

        assert claimed == [*(row.pk for row in colleagues), older_own.pk, newer_own.pk]

    def test_control_without_an_admission_order_the_expedited_task_is_claimed_first(self) -> None:
        expedited = self._expedited_coding()
        self._review(Ticket.Role.REVIEWER)

        claimed = Task.objects.claim_next_pending(claimed_by="test", extra_filter=Task.dispatchable_q())

        assert claimed is not None
        assert claimed.pk == expedited.pk


class TestAFixOfAnOwnMergeRequestIsAdmittedFirst(TestCase):
    """A red or conflicting merge request of ours holds finished work back: its fix seats before any new work."""

    def _new_work(self) -> list[Task]:
        rows = []
        for index, phase in enumerate(["coding", "coding", "coding", "planning"]):
            ticket = Ticket.objects.create(
                role=Ticket.Role.AUTHOR, issue_url=f"https://x/new/{index}", overlay="acme", extra=due_today()
            )
            rows.append(Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase))
        return rows

    def _fix(self, state: str = PullRequest.State.OPEN) -> Task:
        task = _task(phase="debugging", state=Ticket.State.REVIEW_REQUESTED, planned=True)
        url = f"https://x/acme/widgets/-/merge_requests/{task.pk}"
        PullRequest.objects.create(
            ticket=task.ticket, overlay="acme", url=url, repo="acme/widgets", iid=str(task.pk), state=state
        )
        return task

    def _admission_order(self) -> list[int]:
        order = admission_claim_order()
        return list(
            Task.objects.filter(status=Task.Status.PENDING)
            .annotate(**order.annotations)
            .order_by(*order.order_by)
            .values_list("pk", flat=True)
        )

    def test_the_fix_is_claimed_ahead_of_expedited_new_coding_and_planning(self) -> None:
        self._new_work()
        fix = self._fix()

        claimed = Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())

        assert claimed is not None
        assert claimed.pk == fix.pk

    def test_the_fix_on_a_ticket_keyed_on_the_merge_request_itself_is_claimed_first_too(self) -> None:
        self._new_work()
        fix = _task(phase="debugging", state=Ticket.State.PLAN_RECORDED, planned=True)
        RedMrFixAttempt.claim(pr_url=fix.ticket.issue_url, head_sha="a" * 40)

        assert self._admission_order()[0] == fix.pk

    def test_control_a_debugging_task_with_no_open_merge_request_waits_behind_new_expedited_work(self) -> None:
        new_work = self._new_work()
        settled = self._fix(PullRequest.State.MERGED)

        assert self._admission_order() == [*(row.pk for row in new_work[:3]), new_work[3].pk, settled.pk]

    def test_control_coding_on_an_open_merge_request_is_not_lifted(self) -> None:
        new_work = self._new_work()
        coding = self._fix()
        Task.objects.filter(pk=coding.pk).update(phase="coding")

        assert self._admission_order()[0] == new_work[0].pk


class TestAPeriodicTaskGainsAnAge(TestCase):
    def test_one_that_waited_half_a_day_is_lifted_over_continuing_work(self) -> None:
        sweep = _task(phase="backlog_sweep")
        Task.objects.filter(pk=sweep.pk).update(created_at=timezone.now() - dt.timedelta(hours=13))

        assert _score(sweep) > _score(_task(phase="coding"))

    def test_control_a_fresh_one_scores_as_continuing_work(self) -> None:
        assert _score(_task(phase="backlog_sweep")) == _score(_task(phase="coding"))

    def test_the_lift_starts_at_exactly_twelve_hours(self) -> None:
        now = timezone.now()
        sweep = _task(phase="backlog_sweep")
        coding = _task(phase="coding")
        Task.objects.filter(pk=sweep.pk).update(created_at=now - dt.timedelta(hours=12))

        with patch.object(timezone, "now", return_value=now):
            assert _score(sweep) > _score(coding)
            Task.objects.filter(pk=sweep.pk).update(created_at=now - dt.timedelta(hours=12) + dt.timedelta(seconds=1))
            assert _score(sweep) == _score(coding)

    def test_an_architectural_review_ages_the_same_way(self) -> None:
        review = _task(phase="architectural_review")
        Task.objects.filter(pk=review.pk).update(created_at=timezone.now() - dt.timedelta(hours=13))

        assert _score(review) > _score(_task(phase="coding"))

    def test_control_a_coding_task_does_not_age(self) -> None:
        coding = _task(phase="coding")
        fresh = _score(coding)
        Task.objects.filter(pk=coding.pk).update(created_at=timezone.now() - dt.timedelta(hours=40))

        assert _score(coding) == fresh

    def test_an_aged_loop_phase_outranks_a_fresh_colleague_review(self) -> None:
        reviewer = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url="https://x/review/aged", overlay="acme")
        review = Task.objects.create(
            ticket=reviewer, session=Session.objects.create(ticket=reviewer), phase="reviewing"
        )
        architectural = _task(phase="architectural_review")
        Task.objects.filter(pk=architectural.pk).update(created_at=timezone.now() - dt.timedelta(hours=13))

        assert _score(architectural) > _score(review)

    def test_the_escalation_composer_ranks_with_the_loop_lane_and_takes_no_periodic_age_lift(self) -> None:
        composing = _task(phase="escalation_composing")
        Task.objects.filter(pk=composing.pk).update(created_at=timezone.now() - dt.timedelta(hours=13))

        ranked = Task.objects.annotate(**admission_priority_annotations()).get(pk=composing.pk)

        assert getattr(ranked, ADMISSION_LOOP_ALIAS) > 0
        assert _score(composing) == _score(_task(phase="coding"))


class TestTheFirstPlanningOfAnOrderedTicketIsClaimedAheadOfCoding(TestCase):
    def _claimed_first(self, source: StartSource) -> tuple[Task, Task, Task | None]:
        coding = _task(phase="coding", state=Ticket.State.PLAN_RECORDED, planned=True)
        planning = _task(phase="planning")
        approve_start(planning.ticket, by="an admin", source=source)
        return coding, planning, Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())

    def test_a_ticket_started_from_a_terminal_is_planned_before_older_coding(self) -> None:
        _, planning, claimed = self._claimed_first(StartSource.TERMINAL)

        assert claimed is not None
        assert claimed.pk == planning.pk

    def test_a_ticket_an_admin_asked_for_in_a_message_is_planned_before_older_coding(self) -> None:
        _, planning, claimed = self._claimed_first(StartSource.ADMIN_MESSAGE)

        assert claimed is not None
        assert claimed.pk == planning.pk

    def test_control_a_ticket_started_from_a_card_waits_behind_started_coding(self) -> None:
        coding, _, claimed = self._claimed_first(StartSource.CARD)

        assert claimed is not None
        assert claimed.pk == coding.pk

    def test_expedited_coding_still_goes_first(self) -> None:
        expedited = _task(phase="coding", state=Ticket.State.PLAN_RECORDED, planned=True)
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))

        _, _, claimed = self._claimed_first(StartSource.TERMINAL)

        assert claimed is not None
        assert claimed.pk == expedited.pk


def test_the_order_text_names_the_ranked_parts_in_the_order_admission_applies_them() -> None:
    words = {
        f"-{ADMISSION_OWNER_ALIAS}": "admin messages",
        f"-{ADMISSION_LOOP_ALIAS}": "loop-lane work",
        f"-{ADMISSION_OWN_FIX_ALIAS}": "own merge request fixes",
        f"-{ADMISSION_EXPEDITED_ALIAS}": "expedited,",
        f"-{ADMISSION_STARTED_ALIAS}": "started work",
        f"-{ADMISSION_SCORE_ALIAS}": "stage",
    }
    ranked = [part for part in ADMISSION_ORDER if part in words]

    assert ranked == list(words)
    assert [ADMISSION_ORDER_TEXT.index(words[part]) for part in ranked] == sorted(
        ADMISSION_ORDER_TEXT.index(words[part]) for part in ranked
    )


class TestAssignedTicketAdmission(TestCase):
    def test_started_work_then_one_issue_per_repository_in_board_order(self) -> None:
        tasks = {}
        for repo, position in (("alpha", 12), ("bravo", 12), ("bravo", 0), ("alpha", 0)):
            ticket = Ticket.objects.create(
                overlay="acme",
                issue_url=f"https://gitlab.example/org/{repo}/-/issues/{position + 1}",
                extra={"board_position": position},
            )
            tasks[repo, position] = Task.objects.create(
                ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning"
            )
        started = _task(phase="coding", state=Ticket.State.CODED)
        order = admission_claim_order()
        ranked = list(
            Task.objects.filter(status=Task.Status.PENDING).annotate(**order.annotations).order_by(*order.order_by)
        )

        assert ranked[0] == started
        first, second = ("alpha", "bravo") if ranked[1] == tasks["alpha", 0] else ("bravo", "alpha")
        assert ranked[1:] == [tasks[first, 0], tasks[second, 0], tasks[first, 12], tasks[second, 12]]


class TestAMergeRequestTakesTheDueDateOfTheTicketsItWasShippedFor(TestCase):
    def _review_of(self, mr: int, due: str | None) -> Task:
        url = f"https://gitlab.example/org/widgets/-/merge_requests/{mr}"
        if due is not None:
            shipped = Ticket.objects.create(
                overlay="acme", issue_url=f"https://gitlab.example/org/widgets/-/issues/{mr}", extra={"due_date": due}
            )
            recorded = url.replace("org/widgets", "Org/Widgets")
            PullRequest.objects.create(ticket=shipped, overlay="acme", url=recorded, repo="Org/Widgets", iid=str(mr))
        review = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url=url, overlay="acme")
        return Task.objects.create(ticket=review, session=Session.objects.create(ticket=review), phase="reviewing")

    def test_reviews_of_equal_rank_go_earliest_due_date_first_and_undated_last(self) -> None:
        undated = self._review_of(1, None)
        later = self._review_of(2, "2027-01-30")
        earlier = self._review_of(3, "2026-12-24")
        order = admission_claim_order()

        ranked = list(
            Task.objects.filter(status=Task.Status.PENDING).annotate(**order.annotations).order_by(*order.order_by)
        )

        assert ranked == [earlier, later, undated]
