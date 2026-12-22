import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.session_lineage import conversations_open_work_resumes
from teatree.core.answering.answer_waits import planning_replans_owed, tasks_an_answer_will_resume
from teatree.core.modelkit.owner_decision import PLANNING_MARKER, AdminDecision
from teatree.core.models import DeferredQuestion, IssuedSession, Session, Task, TaskAttempt, Ticket
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.loop.mechanical_plan import FreePlan
from teatree.loop.transcript_reclaim_step import reclaim_old_transcripts
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.owner_asks.planning_questions import PlanningAnswerScanner
from tests.factories import planned_ticket
from tests.teatree_loops.dream._transcript_tree import aged_file, session_id

_PLANNER_SESSION = session_id(81)


def _planner(overlay: str) -> Task:
    ticket = planned_ticket(overlay=overlay, state=Ticket.State.WORK_STARTED)
    session = Session.objects.create(ticket=ticket, agent_id="planning")
    return Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)


def _card(planner: Task, topic: str, decision: AdminDecision = AdminDecision.PRODUCT_SCOPE) -> DeferredQuestion:
    return DeferredQuestion.objects.create(
        question="Should the export include archived entries?",
        dedupe_marker=f"{PLANNING_MARKER}{planner.ticket_id}:{topic}",
        task_session=planner.session,
        evidence={"decision": decision.value},
    )


def _answer_on_slack(*cards: DeferredQuestion) -> None:
    DeferredQuestion.objects.filter(pk__in=[card.pk for card in cards]).update(
        answered_at=timezone.now(), answer_text="Include them", resolved_via=DeferredQuestion.ResolvedVia.SLACK
    )


class TestWhatWorkWaitsOn(TestCase):
    def test_a_design_card_waits_on_its_answer_and_then_on_its_replan_until_the_answer_is_applied(self) -> None:
        planner = _planner(CORE_OVERLAY_NAME)
        card = _card(planner, "archived")
        owner_limit = _card(planner, "spend", decision=AdminDecision.MONEY_OR_PLAN)
        waiting_while_pending = tasks_an_answer_will_resume()
        _answer_on_slack(card, owner_limit)
        waiting_while_owed = tasks_an_answer_will_resume()
        owed = planning_replans_owed()
        DeferredQuestion.objects.filter(pk=card.pk).update(applied_at=timezone.now())

        assert (waiting_while_pending, waiting_while_owed, owed) == ([planner], [planner], [(card, planner.ticket)])
        assert tasks_an_answer_will_resume() == []

    def test_a_planning_card_of_a_ticket_no_replan_serves_keeps_nothing(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        store = root / "run-sessions"
        roots = TranscriptRoots(projects_dir=root / "projects", run_sessions_dir=store)
        self.enterContext(patch.object(TranscriptRoots, "default", classmethod(lambda _cls: roots)))
        planner = _planner("t3-another")
        IssuedSession.objects.create(session_id=_PLANNER_SESSION, task=planner)
        TaskAttempt.objects.create(task=planner, exit_code=0, agent_session_id=_PLANNER_SESSION)
        quiet = aged_file(store / _PLANNER_SESSION / "-home-factory-workspace" / f"{_PLANNER_SESSION}.jsonl", 400.0)
        card = _card(planner, "archived")
        pending_keeps = _PLANNER_SESSION in conversations_open_work_resumes()
        _answer_on_slack(card)

        PlanningAnswerScanner().scan()
        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)

        card.refresh_from_db()
        assert (pending_keeps, card.applied_at, planner.child_tasks.exists(), quiet.exists()) == (
            False,
            None,
            False,
            False,
        )
