"""The disk ladder's transcript step deletes by the shared classifier and never starts a dream pass."""

import ast
import time
from pathlib import Path

import pytest

import teatree.loop.transcript_reclaim_step as step_module
import teatree.loops.dream.engine as dream_engine
import teatree.loops.dream.transcript_retention as retention_module
import teatree.loops.dream.transcript_sweep as sweep_module
from teatree.agents.session_lineage import LINEAGE_HARNESS
from teatree.core.modelkit.owner_decision import PLANNING_MARKER, AdminDecision
from teatree.core.models import DeferredQuestion, IssuedSession, Session, Task, TaskAttempt
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.loop.mechanical_plan import FreePlan
from teatree.loop.transcript_reclaim_step import reclaim_old_transcripts
from teatree.loops.dream.transcript_files import TranscriptRoots
from teatree.loops.dream.transcript_retention import RECLAIM_DELETABLE
from tests.factories import planned_ticket
from tests.teatree_loops.dream._transcript_tree import TranscriptTree, aged_file, session_id

pytestmark = pytest.mark.django_db


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TranscriptTree:
    built = TranscriptTree.build(tmp_path / "transcripts")
    monkeypatch.setattr(TranscriptRoots, "default", classmethod(lambda _cls: built.roots))
    return built


class TestTranscriptReclaimStep:
    def test_the_step_deletes_the_deletable_states_and_reports_the_space(self, tree: TranscriptTree) -> None:
        plan = FreePlan(resource="disk")

        freed_gb = reclaim_old_transcripts(plan, deadline=time.monotonic() + 30.0)

        deletable = tree.paths_in(RECLAIM_DELETABLE)
        assert {path for path in tree.expected if not path.exists()} == deletable
        assert freed_gb > 0
        assert f"{len(deletable)} transcript file(s) deleted" in plan.steps[-1]
        assert plan.unfinished == ""

    def test_a_spent_budget_defers_the_step_to_the_next_pass(self, tree: TranscriptTree) -> None:
        plan = FreePlan(resource="disk")

        reclaim_old_transcripts(plan, deadline=time.monotonic() - 1.0)

        assert "budget" in plan.unfinished
        assert all(path.exists() for path in tree.expected)

    def test_the_step_never_runs_a_dream_pass(self, tree: TranscriptTree, monkeypatch: pytest.MonkeyPatch) -> None:
        def _no_dreaming(*_args: object, **_kwargs: object) -> None:
            pytest.fail("the disk reclaim started a dream pass")

        monkeypatch.setattr(dream_engine, "run_consolidation", _no_dreaming)

        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)

        assert tree.never_read_but_old.exists()

    def test_the_reclaim_modules_do_not_import_the_dream_engine(self) -> None:
        for module in (step_module, sweep_module, retention_module):
            source = ast.parse(Path(module.__file__ or "").read_text(encoding="utf-8"))
            imported = {
                node.module for node in ast.walk(source) if isinstance(node, ast.ImportFrom) and node.module is not None
            }
            assert not {name for name in imported if name.endswith(("dream.engine", "dream.distill"))}, module

    def test_the_step_states_come_from_the_shared_classifier(self) -> None:
        assert sweep_module.RECLAIM_SWEEP.deletable is retention_module.RECLAIM_DELETABLE
        assert sweep_module.TranscriptCensus is retention_module.TranscriptCensus


OPEN, PARKED, DONE, PLANNER, OTHER_LANE = session_id(31), session_id(32), session_id(33), session_id(34), session_id(35)


@pytest.fixture
def run_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store = tmp_path / "run-sessions"
    roots = TranscriptRoots(projects_dir=tmp_path / "projects", run_sessions_dir=store)
    monkeypatch.setattr(TranscriptRoots, "default", classmethod(lambda _cls: roots))
    return store


def _quiet_conversation(store: Path, name: str) -> Path:
    return aged_file(store / name / "-home-factory-workspace" / f"{name}.jsonl", 40.0)


def _ran_in(
    session: str,
    status: Task.Status,
    *,
    phase: str = "coding",
    lane: str = LINEAGE_HARNESS,
    overlay: str = "",
    **fields: object,
) -> Task:
    ticket = planned_ticket(overlay=overlay)
    session_row = Session.objects.create(ticket=ticket, agent_id=phase)
    task = Task.objects.create(ticket=ticket, session=session_row, phase=phase, status=status, **fields)
    IssuedSession.objects.create(session_id=session, task=task)
    TaskAttempt.objects.create(task=task, exit_code=0, selected_harness=lane, agent_session_id=session)
    return task


class TestWhatOpenWorkWouldResumeIsKept:
    def test_an_open_tasks_and_a_parked_tasks_conversations_stay_and_a_finished_ones_goes(
        self, run_store: Path
    ) -> None:
        _ran_in(OPEN, Task.Status.PENDING, session_continuation=Task.SessionContinuation.SELF)
        DeferredQuestion.objects.create(question="Which base?", parked_task=_ran_in(PARKED, Task.Status.COMPLETED))
        _ran_in(DONE, Task.Status.COMPLETED)
        kept = [_quiet_conversation(run_store, OPEN), _quiet_conversation(run_store, PARKED)]
        gone = _quiet_conversation(run_store, DONE)

        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)

        assert [path.exists() for path in (*kept, gone)] == [True, True, False]

    def test_the_parked_conversation_goes_once_its_question_is_answered(self, run_store: Path) -> None:
        question = DeferredQuestion.objects.create(
            question="Which base?", parked_task=_ran_in(PARKED, Task.Status.COMPLETED)
        )
        parked = _quiet_conversation(run_store, PARKED)
        DeferredQuestion.consume(question.pk, answer="main")

        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)

        assert not parked.exists()

    def test_a_parked_conversation_on_another_cli_lane_stays(self, run_store: Path) -> None:
        DeferredQuestion.objects.create(
            question="Which base?", parked_task=_ran_in(OTHER_LANE, Task.Status.COMPLETED, lane="another_cli_lane")
        )
        parked = _quiet_conversation(run_store, OTHER_LANE)

        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)

        assert parked.exists()

    def test_a_planning_runs_conversation_stays_until_its_card_is_answered_off_the_admin_channels(
        self, run_store: Path
    ) -> None:
        planner = _ran_in(PLANNER, Task.Status.COMPLETED, phase="planning", overlay=CORE_OVERLAY_NAME)
        question = DeferredQuestion.objects.create(
            question="Which base?",
            dedupe_marker=f"{PLANNING_MARKER}{planner.ticket_id}:base",
            task_session=planner.session,
            evidence={"decision": AdminDecision.ARCHITECTURE.value},
        )
        quiet = _quiet_conversation(run_store, PLANNER)

        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)
        kept_while_pending = quiet.exists()
        DeferredQuestion.consume(question.pk, answer="main")
        reclaim_old_transcripts(FreePlan(resource="disk"), deadline=time.monotonic() + 30.0)

        assert (kept_while_pending, quiet.exists()) == (True, False)
