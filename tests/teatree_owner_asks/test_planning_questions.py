import io
import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.session_lineage import resume_session_id
from teatree.core.answering.question_coordinator import Delegation, settle_as_agent
from teatree.core.gates.issue_coverage import IssueRead, IssueUnreadableError
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, IssuedSession, Session, Task, TaskAttempt, Ticket
from teatree.core.models.ticket_start_record import StartSource, approve_start, start_refusal
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_targets import Addressee, question_addressee, resolve_ticket_addressee
from teatree.core.notify_types import NotifyOptions
from teatree.loop.mechanical_plan import FreePlan
from teatree.loop.transcript_reclaim_step import reclaim_old_transcripts
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.operators.operator_link import invite
from teatree.ops.models.operator import Operator, OperatorRole
from teatree.owner_asks.planning_questions import PlanningAnswerScanner, question_recipient
from tests._admin_channel_kit import ADMIN_CHANNEL
from tests._merge_chain_fixtures import planned_ticket
from tests._owner_channel import answer_on_slack
from tests.teatree_loops.dream._transcript_tree import aged_file, session_id

pytestmark = pytest.mark.django_db

_PLANNER_SESSION = session_id(77)


def question_for(ticket: Ticket, *, decision: AdminDecision = AdminDecision.PRODUCT_SCOPE) -> DeferredQuestion:
    session = Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id="planning-question")
    return DeferredQuestion.record(
        "Should the export include archived entries?",
        dedupe_marker=f"planning:{ticket.pk}:archived-entries",
        task_session=session,
        card=QuestionCard(
            decision=decision,
            checked=("The specification does not describe archived entries.",),
            blocker="The product decision is not documented.",
            why="The plan needs a provisional default for archived entries.",
            options=(
                CardOption("Exclude them", "continue without archived entries", recommended=True),
                CardOption("Include them", "include archived entries in the export"),
            ),
        ),
        composed=True,
    )


class TestPlanningQuestions:
    @pytest.mark.parametrize("assignees", [[{"username": "Planner"}], [{"username": "factory-bot"}], []])
    def test_planning_card_recipient_follows_the_assignee(self, assignees: list[dict[str, str]]) -> None:
        Operator.objects.update_or_create(
            gitlab_handle=next(iter(Operator.objects.admin_handles()), "owner"),
            defaults={"slack_id": "UOWNER", "role": OperatorRole.ADMIN},
        )
        Operator.objects.create(gitlab_handle="planner", slack_id="UPLANNER")
        Operator.objects.create(gitlab_handle="factory-bot", slack_id="UBOT")
        invite("planner")
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        payload = IssueRead(payload={"state": "opened", "assignees": assignees}, is_open=True)
        backend = MagicMock()
        backend.open_dm.return_value = "DPLANNING"
        backend.post_message.return_value = {"ok": True, "ts": "1800000000.000001"}
        backend.get_permalink.return_value = "https://example.slack.com/archives/DPLANNING/p1800000000000001"

        with (
            patch("teatree.core.gates.issue_coverage.read_ticket_issue", return_value=payload),
            patch("teatree.owner_asks.planning_questions.declared_identities_for_url", return_value=("factory-bot",)),
        ):
            target = question_addressee(row, owner_id="UOWNER")
            delivered = resolve_ticket_addressee(ticket.pk, owner_id="UOWNER", question_id=row.pk)
            outcome = notify_user_outcome(
                row.question,
                kind=NotifyKind.QUESTION,
                idempotency_key=f"mirror-deferred-question:{row.pk}",
                audience=NotifyAudience.ADMIN_QUESTION,
                options=NotifyOptions(backend=backend, user_id="UOWNER", ticket_id=ticket.pk, question_id=row.pk),
            )

        assert outcome.sent
        if assignees and assignees[0]["username"] == "Planner":
            assert target == delivered == Addressee("UPLANNER", is_owner=False, person="gitlab:planner")
            backend.open_dm.assert_called_once_with("UPLANNER")
        else:
            assert target == delivered == Addressee("UOWNER", is_owner=False, channel=ADMIN_CHANNEL)
            backend.open_dm.assert_not_called()
            assert backend.post_message.call_args.kwargs["channel"] == ADMIN_CHANNEL

    def test_an_unknown_operator_uses_the_owner_until_registered(self) -> None:
        assert Operator.objects.card_recipient("unregistered", owner_id="UOWNER") == "UOWNER"

    def test_unreadable_assignment_names_nobody_and_the_card_goes_to_the_admin_channel(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        unassigned = IssueRead(payload={"state": "opened", "assignees": []}, is_open=True)
        with patch("teatree.core.gates.issue_coverage.read_ticket_issue", return_value=unassigned):
            assert question_recipient(row, ticket, "UOWNER") == Addressee("UOWNER", is_owner=True)

        with patch("teatree.core.gates.issue_coverage.read_ticket_issue", side_effect=IssueUnreadableError("offline")):
            assert question_recipient(row, ticket, "UOWNER") is None
            assert question_addressee(row, owner_id="UOWNER") == Addressee(
                "UOWNER", is_owner=False, channel=ADMIN_CHANNEL
            )

    @pytest.mark.parametrize(
        "decision",
        [AdminDecision.CREDENTIALS, AdminDecision.MONEY_OR_PLAN, AdminDecision.PUBLIC_POST, AdminDecision.IRREVERSIBLE],
    )
    def test_planning_never_redirects_an_owner_limit(self, decision: AdminDecision) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        with patch("teatree.core.gates.issue_coverage.read_ticket_issue") as forge:
            assert question_addressee(question_for(ticket, decision=decision), owner_id="UOWNER").user_id == "UOWNER"
        forge.assert_not_called()

    def test_planning_brief_adapts_the_interview_without_waiting(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id="planning-brief")
        task = Task.objects.create(ticket=ticket, session=session, phase="planning")

        brief = "\n".join(phase_specific_lines(task, []))

        assert "grilling" in brief
        assert "provisional" in brief
        assert "Do not wait" in brief
        assert "Read the recorded decisions and the decision documents of this brief before you ask" in brief
        assert "list the sources you read among the card's checked facts" in brief
        assert "A second card while one is open is refused, except a question only the owner decides." in brief
        assert f"planning:{ticket.pk}:" in brief
        task.phase = "coding"
        assert "HEADLESS GRILLING" not in "\n".join(phase_specific_lines(task, []))

    def test_planning_answer_updates_context_once_without_parking_the_plan(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            answered_at=timezone.now(), answer_text="Include them", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        assert len(PlanningAnswerScanner().scan()) == 1
        assert PlanningAnswerScanner().scan() == []
        row.refresh_from_db()
        ticket.refresh_from_db()
        assert row.applied_at is not None
        assert "Include them" in ticket.context
        assert row.question in ticket.context
        assert ticket.state == Ticket.State.WORK_STARTED
        assert not ticket.tasks.exists()

    @pytest.mark.parametrize("channel", [DeferredQuestion.ResolvedVia.SLACK, DeferredQuestion.ResolvedVia.OPERATOR])
    def test_a_planning_answer_resumes_the_planning_run_that_asked_so_the_plan_is_redone_on_it(
        self, channel: str
    ) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=row.task_session, phase="planning", status=Task.Status.COMPLETED
        )
        DeferredQuestion.objects.filter(pk=row.pk).update(
            answered_at=timezone.now(), answer_text="Include them", resolved_via=channel
        )

        [signal] = PlanningAnswerScanner().scan()
        assert PlanningAnswerScanner().scan() == []

        [resumed] = planner.child_tasks.all()
        assert signal.payload["replanned"] is True
        assert resumed.phase == "planning"
        assert resumed.status == Task.Status.PENDING
        assert "Include them" in resumed.execution_reason

    @pytest.mark.real_start_gate
    def test_a_held_planner_keeps_the_answer_until_it_can_resume_once(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=row.task_session, phase="planning", status=Task.Status.COMPLETED
        )
        assert start_refusal(ticket, phase="planning")
        DeferredQuestion.objects.filter(pk=row.pk).update(
            answered_at=timezone.now(), answer_text="Include them", resolved_via=DeferredQuestion.ResolvedVia.OPERATOR
        )

        PlanningAnswerScanner().scan()
        row.refresh_from_db()
        assert row.applied_at is None
        assert not planner.child_tasks.exists()

        approve_start(ticket, by="owner", source=StartSource.CARD)
        [signal] = PlanningAnswerScanner().scan()
        assert signal.payload["replanned"]
        assert PlanningAnswerScanner().scan() == []
        row.refresh_from_db()
        ticket.refresh_from_db()
        assert row.applied_at is not None
        assert ticket.context.count(row.question) == 1
        assert "Include them" in planner.child_tasks.get().execution_reason

    @pytest.mark.parametrize("state", sorted(Ticket.finished_states()))
    def test_an_answer_applied_after_the_work_is_over_is_kept_and_plans_nothing_again(self, state: str) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=row.task_session, phase="planning", status=Task.Status.COMPLETED
        )
        Ticket.objects.filter(pk=ticket.pk).update(state=state)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            answered_at=timezone.now(), answer_text="Include them", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        [signal] = PlanningAnswerScanner().scan()

        assert signal.payload["replanned"] is False
        assert not planner.child_tasks.exists()
        row.refresh_from_db()
        assert row.applied_at is not None

    @pytest.mark.parametrize("channel", [DeferredQuestion.ResolvedVia.AGENT, DeferredQuestion.ResolvedVia.LOCAL])
    def test_agent_and_unverified_local_answers_do_not_resume_planning(self, channel: str) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            answered_at=timezone.now(), answer_text="Include them", resolved_via=channel
        )

        assert PlanningAnswerScanner().scan() == []
        row.refresh_from_db()
        assert row.applied_at is None

    def test_a_planning_card_an_agent_settles_resumes_no_planning_run(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=row.task_session, phase="planning", status=Task.Status.COMPLETED
        )

        settle_as_agent(row, "Include them", Delegation(actor="coordinator", rule="Owner answer on 41", evidence={}))

        assert not planner.child_tasks.exists()

    def test_an_owner_answer_on_slack_redoes_the_plan_once_through_the_planning_scanner(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=row.task_session, phase="planning", status=Task.Status.COMPLETED
        )

        answer_on_slack(row, "Include them")
        resumed_as_the_answer_landed = planner.child_tasks.count()
        PlanningAnswerScanner().scan()

        assert (resumed_as_the_answer_landed, planner.child_tasks.count()) == (0, 1)

    def test_the_planning_runs_conversation_outlives_its_answer_until_the_replan_resumes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = tmp_path / "run-sessions"
        roots = TranscriptRoots(projects_dir=tmp_path / "projects", run_sessions_dir=store)
        monkeypatch.setattr(TranscriptRoots, "default", classmethod(lambda _cls: roots))
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        row = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=row.task_session, phase="planning", status=Task.Status.COMPLETED
        )
        IssuedSession.objects.create(session_id=_PLANNER_SESSION, task=planner)
        TaskAttempt.objects.create(task=planner, exit_code=0, agent_session_id=_PLANNER_SESSION)
        quiet = aged_file(store / _PLANNER_SESSION / "-home-factory-workspace" / f"{_PLANNER_SESSION}.jsonl", 40.0)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            answered_at=timezone.now(), answer_text="Include them", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)
        PlanningAnswerScanner().scan()

        assert (quiet.exists(), resume_session_id(planner.child_tasks.get())) == (True, _PLANNER_SESSION)

    def test_a_planning_card_recorded_without_a_session_is_applied_to_the_ticket_its_marker_names(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        asked = question_for(ticket)
        planner = Task.objects.create(
            ticket=ticket, session=asked.task_session, phase="planning", status=Task.Status.COMPLETED
        )
        DeferredQuestion.objects.filter(pk=asked.pk).update(
            task_session=None,
            answered_at=timezone.now(),
            answer_text="Include them",
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
        )

        [signal] = PlanningAnswerScanner().scan()

        asked.refresh_from_db()
        ticket.refresh_from_db()
        assert asked.applied_at is not None
        assert "Include them" in ticket.context
        assert signal.payload["replanned"] is True
        assert planner.child_tasks.get().phase == "planning"

    def test_planning_answer_ignores_cards_outside_the_planning_scope(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        owner_limit = question_for(ticket, decision=AdminDecision.CREDENTIALS)
        orphan = DeferredQuestion.record("Which output format?", dedupe_marker="planning:missing:format", composed=True)
        DeferredQuestion.objects.filter(pk__in=[owner_limit.pk, orphan.pk]).update(
            answered_at=timezone.now(), answer_text="Proceed", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )

        assert PlanningAnswerScanner().scan() == []
        assert not DeferredQuestion.objects.filter(
            pk__in=[owner_limit.pk, orphan.pk], applied_at__isnull=False
        ).exists()

    def test_cli_records_a_provisional_scope_question_without_parking(self) -> None:
        ticket = planned_ticket(Ticket.State.WORK_STARTED)
        sample = question_for(ticket)
        sample.mark_stale("the plan moved on")
        out = io.StringIO()
        with (
            patch("teatree.core.management.commands.questions.resolve_invoking_ticket", return_value=ticket),
            patch("teatree.core.management.commands.questions.hand_to_coordinator", return_value="sent to coordinator"),
        ):
            call_command(
                "questions",
                "record",
                "Should the export include drafts?",
                "--dedupe-marker",
                f"planning:{ticket.pk}:drafts",
                "--decision",
                "product_scope",
                "--checked",
                "The specification does not describe drafts.",
                "--why",
                "The plan needs a provisional default for drafts.",
                "--blocker",
                "The product decision is not documented.",
                "--options",
                sample.options_json,
                stdout=out,
            )

        row = DeferredQuestion.objects.get(dedupe_marker=f"planning:{ticket.pk}:drafts")
        assert row.evidence["decision"] == "product_scope"
        assert row.task_session_id == sample.task_session_id
        assert json.loads(row.options_json)[0]["recommended"]
        assert f"recorded #{row.pk}" in out.getvalue()
        assert row.is_pending
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
