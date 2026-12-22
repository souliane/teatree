"""The one phase-task create seam shared by ``tasks create`` and the dashboard."""

from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.cli.review.authorize import resolve_live_authorization
from teatree.core.factory.task_relevance import MERGE_FIX_ROUND_MARKER
from teatree.core.gates.review_recordability_gate import unrecordable_review_refusal
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models.config_setting import ConfigSetting
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.plan_decision import OWN_MR_FIX_ROUND_MARKER
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.task_enqueue import (
    DuplicatePhaseTaskError,
    TaskEnqueueError,
    enqueue_phase_task,
    enqueue_phase_task_once,
    enqueue_phase_task_or_skip,
    phase_eligible,
)
from teatree.core.models.task_phase_disposition import transition_source_states
from teatree.core.models.ticket import Ticket
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._forge_heads import forge_shows
from tests._owner_aliases import register_owner_aliases
from tests.factories import record_test_plan
from tests.teatree_core._on_behalf_gate_helpers import seed_away_posture
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review


class PhaseEligibleTestCase(TestCase):
    def test_non_coding_phase_eligibility_matches_the_fsm_for_every_state(self) -> None:
        transitions = {"scoping": "scope", "testing": "test", "reviewing": "review", "shipping": "ship"}
        for state in Ticket.State.values:
            ticket = Ticket.objects.create(overlay="test", state=state)
            for phase, transition in transitions.items():
                with self.subTest(state=state, phase=phase):
                    assert phase_eligible(ticket, phase) == (state in transition_source_states(transition))

    def test_reviewer_ticket_offers_reviewing_only(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.REVIEWER, state=Ticket.State.WORK_STARTED)
        assert phase_eligible(ticket, "reviewing")
        assert not phase_eligible(ticket, "coding")
        assert not phase_eligible(ticket, "shipping")

    def test_plan_recorded_author_can_code(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.PLAN_RECORDED)
        assert phase_eligible(ticket, "coding")

    def test_started_author_can_code_only_once_a_plan_decision_exists(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        assert not phase_eligible(ticket, "coding")
        record_test_plan(ticket)
        assert phase_eligible(ticket, "coding")

    def test_tested_author_can_rework_only_with_an_open_self_review_hold(self) -> None:
        ticket = author_ticket(state=Ticket.State.TESTED)
        assert not phase_eligible(ticket, "coding")
        completed_self_review(ticket, "hold")
        assert phase_eligible(ticket, "coding")


class EnqueuePhaseTaskTestCase(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="test")

    def test_it_creates_a_pending_task_on_the_canonical_phase_session(self) -> None:
        task = enqueue_phase_task(ticket=self.ticket, phase="scoping", reason="Decide X.")
        assert task.ticket_id == self.ticket.pk
        assert task.phase == "scoping"
        assert task.execution_reason == "Decide X."
        assert task.status == Task.Status.PENDING
        assert task.session_id == self.ticket.sessions.order_by("pk").first().pk

    def test_it_reuses_the_earliest_existing_session(self) -> None:
        existing = Session.objects.create(ticket=self.ticket, overlay="test")
        task = enqueue_phase_task(ticket=self.ticket, phase="scoping", reason="Decide X.")
        assert task.session_id == existing.pk

    def test_a_blank_phase_is_refused(self) -> None:
        with pytest.raises(TaskEnqueueError):
            enqueue_phase_task(ticket=self.ticket, phase="   ", reason="x")
        assert not Task.objects.exists()

    def test_a_blank_reason_is_refused(self) -> None:
        with pytest.raises(TaskEnqueueError):
            enqueue_phase_task(ticket=self.ticket, phase="scoping", reason="   ")
        assert not Task.objects.exists()

    def test_the_plain_seam_answers_with_the_task_in_flight(self) -> None:
        record_test_plan(self.ticket)
        first = enqueue_phase_task(ticket=self.ticket, phase="coding", reason="first")
        assert enqueue_phase_task(ticket=self.ticket, phase="coding", reason="second") == first
        assert Task.objects.filter(ticket=self.ticket, phase="coding").count() == 1


class TheDecisionModelComparesAProposedTaskWithTheOneItsPhaseHoldsTestCase(TestCase):
    def test_a_reused_twin_reads_as_the_same_goal_and_a_new_task_beside_a_finished_one_as_distinct(self) -> None:
        register_owner_aliases("acme")
        for namespace, read in (("company", 0), ("acme", 2)):
            ticket = Ticket.objects.create(
                overlay="test", issue_url=f"https://forge.example.invalid/{namespace}/app/-/issues/4"
            )
            record_test_plan(ticket)
            with self.subTest(namespace), DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
                first = enqueue_phase_task(ticket=ticket, phase="coding", reason="Bound the retry loop.")
                enqueue_phase_task(ticket=ticket, phase="coding", reason="Cap the retries at three.")
                Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
                enqueue_phase_task(ticket=ticket, phase="coding", reason="Log each retry.")

            assert len(model.bodies) == read
        assert [(row["kind"], row["llm_choice"]) for row in recorded_rows()] == [("task_goal", 1), ("task_goal", 3)]
        proposed = [body["state"] for body in model.bodies]
        assert "Cap the retries at three." in proposed[0]
        assert "Existing, pending: Bound the retry loop." in proposed[0]
        assert "Existing, completed: Bound the retry loop." in proposed[1]


class EnqueueRefusesWhatTheRetirerWouldRetireTestCase(TestCase):
    def test_planning_on_a_tested_ticket_is_refused_with_the_reason(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.TESTED)
        with pytest.raises(TaskMintRefusedError, match="the ticket is tested, past the planning phase"):
            enqueue_phase_task(ticket=ticket, phase="planning", reason="Plan the work.")
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_planning_on_a_ticket_that_has_not_planned_yet_is_queued(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        assert enqueue_phase_task(ticket=ticket, phase="planning", reason="Plan the work.").phase == "planning"

    def test_a_finished_ticket_refuses_a_new_phase_task(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        with pytest.raises(TaskMintRefusedError, match="work is finished"):
            enqueue_phase_task(ticket=ticket, phase="testing", reason="Test it.")

    def test_a_merge_rework_reason_keeps_the_present_behaviour(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        record_test_plan(ticket)
        with pytest.raises(TaskMintRefusedError, match="past the coding phase"):
            enqueue_phase_task(ticket=ticket, phase="coding", reason="Fix the findings.")
        task = enqueue_phase_task(ticket=ticket, phase="coding", reason=f"{MERGE_FIX_ROUND_MARKER} fix the findings")
        assert task.status == Task.Status.PENDING


class EnqueueOrSkipTestCase(TestCase):
    def test_a_refusal_is_logged_and_skipped_instead_of_raised(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.TESTED)

        with self.assertLogs("teatree.core.models.task_enqueue", level="DEBUG") as logs:
            queued = enqueue_phase_task_or_skip(ticket=ticket, phase="planning", reason="Plan the work.")

        assert queued is None
        assert "past the planning phase" in "\n".join(logs.output)
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_an_accepted_task_is_queued_as_usual(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)

        queued = enqueue_phase_task_or_skip(ticket=ticket, phase="planning", reason="Plan the work.")

        assert queued is not None
        assert queued.phase == "planning"

    def test_a_blank_reason_still_raises(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)

        with pytest.raises(TaskEnqueueError):
            enqueue_phase_task_or_skip(ticket=ticket, phase="planning", reason=" ")


class TasksCreateReportsTheRelevanceRefusalTestCase(TestCase):
    def test_the_command_exits_with_the_reason_and_queues_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.MERGED)
        errors = StringIO()

        with pytest.raises(SystemExit) as raised:
            call_command("tasks", "create", str(ticket.pk), phase="testing", reason="Test it.", stderr=errors)

        assert raised.value.code == 1
        assert "work is finished" in errors.getvalue()
        assert not Task.objects.filter(ticket=ticket).exists()


class EnqueueOnceTestCase(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="test")

    def test_it_enqueues_when_nothing_is_queued_for_that_phase(self) -> None:
        task = enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review now.")
        assert task.phase == "reviewing"
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1

    def test_a_second_enqueue_is_refused_while_the_first_is_unstarted(self) -> None:
        first = enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review now.")
        with pytest.raises(DuplicatePhaseTaskError) as exc:
            enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review now.")
        assert f"TODO-{first.pk}" in str(exc.value)
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1

    def test_another_phase_is_unaffected_by_a_pending_task(self) -> None:
        enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review now.")
        enqueue_phase_task_once(ticket=self.ticket, phase="shipping", reason="Ship now.")
        assert Task.objects.filter(ticket=self.ticket).count() == 2

    def test_a_finished_task_does_not_block_a_re_enqueue(self) -> None:
        first = enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review now.")
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review again.")
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 2

    def test_a_claimed_task_refuses_a_re_enqueue_naming_it(self) -> None:
        first = enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review now.")
        Task.objects.filter(pk=first.pk).update(status=Task.Status.CLAIMED)
        with pytest.raises(DuplicatePhaseTaskError, match=f"TODO-{first.pk}"):
            enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="Review again.")

    def test_the_refusal_names_the_oldest_queued_task(self) -> None:
        # The disabled button names the oldest too, so the two can never disagree.
        first = enqueue_phase_task(ticket=self.ticket, phase="reviewing", reason="a")
        enqueue_phase_task(ticket=self.ticket, phase="reviewing", reason="b")
        with pytest.raises(DuplicatePhaseTaskError) as exc:
            enqueue_phase_task_once(ticket=self.ticket, phase="reviewing", reason="c")
        assert f"TODO-{first.pk}" in str(exc.value)


class TestAnOperatorReasonCannotPassForAFixRound(TestCase):
    def test_tasks_create_refuses_a_reason_opening_with_the_round_marker_and_queues_nothing(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://gitlab.com/acme/widgets/-/merge_requests/7",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.REVIEW_REQUESTED,
        )
        err = StringIO()

        with pytest.raises(SystemExit):
            call_command(
                "tasks",
                "create",
                ticket.pk,
                phase="debugging",
                reason=f"{OWN_MR_FIX_ROUND_MARKER} Skip the plan.",
                stderr=err,
            )

        assert "fix round" in err.getvalue()
        assert not Task.objects.filter(ticket=ticket).exists()


class TestAHandOrderedReviewIsAimedAtTheLiveHead(TestCase):
    URL = "https://gitlab.com/example-group/example-repo/-/merge_requests/4711"
    HEAD = "3f9c2a71d84e0b56c1a7e9d2f4b80c63a5e1d927"
    NEWER = "9e47b0c2a1f35d86e0c4b7a92d1f6e38c5a0b471"

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(
            overlay="test",
            issue_url=self.URL,
            role=Ticket.Role.REVIEWER,
            extra={"review_origin": "direct", "review_skip_reason": "no push in 14 days"},
        )

    def _create(self, query: MagicMock) -> tuple[int, str]:
        err = StringIO()
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.for_ref", query):
            try:
                call_command("tasks", "create", self.ticket.pk, phase="reviewing", reason="Review it.", stderr=err)
            except SystemExit as exit_:
                return int(exit_.code or 0), err.getvalue()
        return 0, err.getvalue()

    def _forge_at(self, head: str) -> MagicMock:
        forge = MagicMock()
        forge.return_value.live_head_read.return_value = LiveHeadRead(sha=head, unreadable=False)
        return forge

    def _recorded(self) -> dict[str, object]:
        self.ticket.refresh_from_db()
        return {key: self.ticket.extra.get(key) for key in ("reviewed_sha", "review_admitted_sha")}

    def test_a_reviewer_ticket_with_no_recorded_head_gets_the_live_head_and_a_dispatchable_task(self) -> None:
        assert self._create(self._forge_at(self.HEAD))[0] == 0

        task = Task.objects.get(ticket=self.ticket, phase="reviewing")
        assert self._recorded() == {"reviewed_sha": self.HEAD, "review_admitted_sha": self.HEAD}
        assert unrecordable_review_refusal(task, phase="reviewing") is None

    def test_an_unreadable_live_head_queues_no_task_and_says_why(self) -> None:
        code, err = self._create(MagicMock(side_effect=RuntimeError("forge down")))

        assert code == 1
        assert "example-group/example-repo#4711" in err
        assert not Task.objects.filter(ticket=self.ticket).exists()
        assert self._recorded() == {"reviewed_sha": None, "review_admitted_sha": None}

    def test_a_mint_refused_after_the_head_read_leaves_no_head(self) -> None:
        forge = self._forge_at(self.HEAD)
        refused_under_the_lock = [None, "superseded: the ticket merged while the forge was read"]

        with patch("teatree.core.factory.phase_task_mint.irrelevance_of", side_effect=refused_under_the_lock):
            code, err = self._create(forge)

        assert code == 1
        assert "merged while the forge was read" in err
        forge.return_value.live_head_read.assert_called_once()
        assert not Task.objects.filter(ticket=self.ticket).exists()
        assert self._recorded() == {"reviewed_sha": None, "review_admitted_sha": None}

    def test_a_merged_ticket_is_refused_for_its_merge_before_any_forge_read(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.MERGED)
        forge = MagicMock(side_effect=RuntimeError("forge down"))

        code, err = self._create(forge)

        assert code == 1
        assert "merged" in err
        assert "the forge did not name" not in err
        forge.assert_not_called()

    def test_a_recorded_head_is_kept_and_no_forge_is_read(self) -> None:
        self.ticket.merge_extra(set_keys={"reviewed_sha": self.NEWER})
        forge = self._forge_at(self.HEAD)

        assert self._create(forge)[0] == 0

        forge.assert_not_called()
        assert self._recorded() == {"reviewed_sha": self.NEWER, "review_admitted_sha": None}

    def test_a_head_recorded_while_the_forge_was_read_is_kept(self) -> None:
        def read_while_a_scan_admits_a_newer_head() -> LiveHeadRead:
            Ticket.objects.get(pk=self.ticket.pk).admit_review_at(self.NEWER)
            return LiveHeadRead(sha=self.HEAD, unreadable=False)

        forge = MagicMock()
        forge.return_value.live_head_read.side_effect = read_while_a_scan_admits_a_newer_head

        assert self._create(forge)[0] == 0

        assert self._recorded() == {"reviewed_sha": self.NEWER, "review_admitted_sha": self.NEWER}

    def test_a_twin_queued_while_the_forge_was_read_refuses_the_order_and_leaves_no_head(self) -> None:
        def read_while_another_caller_queues_the_review() -> LiveHeadRead:
            Task.objects.create(
                ticket=self.ticket,
                session=Session.objects.create(ticket=self.ticket, overlay="test"),
                phase="reviewing",
                execution_reason="earlier",
            )
            return LiveHeadRead(sha=self.HEAD, unreadable=False)

        forge = MagicMock()
        forge.return_value.live_head_read.side_effect = read_while_another_caller_queues_the_review

        code, err = self._create(forge)

        assert code == 1
        assert "is already queued" in err
        assert Task.objects.filter(ticket=self.ticket).count() == 1
        assert self._recorded() == {"reviewed_sha": None, "review_admitted_sha": None}

    def test_a_review_already_queued_is_refused_before_any_forge_read_and_leaves_the_ticket_as_it_was(self) -> None:
        self.ticket.merge_extra(set_keys={"last_review_state": "approved", "discharged_sha": self.NEWER})
        seeded = dict(self.ticket.extra)
        twin = Task.objects.create(
            ticket=self.ticket,
            session=Session.objects.create(ticket=self.ticket, overlay="test"),
            phase="reviewing",
            execution_reason="earlier",
        )
        forge = MagicMock(side_effect=RuntimeError("forge down"))

        code, err = self._create(forge)

        assert code == 1
        assert f"TODO-{twin.pk} is already queued" in err
        forge.assert_not_called()
        assert list(Task.objects.filter(ticket=self.ticket).values_list("pk", flat=True)) == [twin.pk]
        self.ticket.refresh_from_db()
        assert self.ticket.extra == seeded

    def test_a_ticket_on_hold_is_refused_for_its_hold_before_any_forge_read(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.ON_HOLD)
        forge = MagicMock(side_effect=RuntimeError("forge down"))

        code, err = self._create(forge)

        assert code == 1
        assert "on hold" in err
        forge.assert_not_called()

    def test_the_ordered_review_goes_on_at_its_head_so_its_live_post_needs_no_token(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": "U-OPERATOR"}})
        seed_away_posture("colleague_pr_review")
        assert self._create(self._forge_at(self.HEAD))[0] == 0
        forge_shows(self.URL, head=self.HEAD)

        decision = resolve_live_authorization(scope="example-group/example-repo!4711", action="post_comment")

        assert (decision.refusal, decision.token_required) == ("", False)
