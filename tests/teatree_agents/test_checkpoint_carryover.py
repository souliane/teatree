"""The brief after a deploy checkpoint points the next run at the work the parked run left in the checkout.

A drain parks each in-flight run at its next heartbeat, and the next claim resumes that
conversation when its harness can: the Claude SDK session or the pydantic
thread. When it cannot (another harness took the task, a metered run with no server session,
or a lost session file), the new run starts a fresh conversation in the same checkout. Its
brief must then say so, or it redoes the work from scratch.
"""

from pathlib import Path

from django.test import TestCase
from django.utils import timezone

import teatree
from teatree.agents.checkpoint_carryover import (
    CHECKPOINT_CARRYOVER_HEADER,
    LEASE_LAPSE_CARRYOVER_HEADER,
    OPERATOR_PAUSE_CARRYOVER_HEADER,
)
from teatree.agents.prompt import build_task_prompt
from teatree.agents.runner import HarnessOutcome, _outcome_failure
from teatree.agents.session_lineage import resume_session_id
from teatree.agents.usage_window import record_park
from teatree.core.modelkit.task_failure_taxonomy import LEASE_LAPSED_PREFIX
from teatree.core.models import IssuedSession, Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_operator_pause import release_operator_pause
from tests.teatree_agents._sdk_fake import result_message

_SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"


def _checkpointed() -> HarnessOutcome:
    return HarnessOutcome(
        agent_text="half-way through the change",
        result_message=result_message(
            session_id=_SESSION,
            subtype="error_during_execution",
            is_error=True,
            num_turns=12,
            usage={"input_tokens": 900, "output_tokens": 300},
        ),
        stuck_reason="checkpoint: this worker is quiescing for a rolling deploy",
        checkpointed=True,
    )


class TestTheBriefAfterADeployCheckpoint(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/420")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        self.task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)
        self.task.claim(claimed_by="worker-A", lease_seconds=900)

    def test_it_points_the_next_run_at_the_checkout(self) -> None:
        _outcome_failure(self.task, _checkpointed(), phase="coding")
        self.task.refresh_from_db()

        prompt = build_task_prompt(self.task)

        assert CHECKPOINT_CARRYOVER_HEADER in prompt
        assert "git status" in prompt
        assert "instead of starting over" in prompt

    def test_a_task_never_parked_carries_nothing(self) -> None:
        assert CHECKPOINT_CARRYOVER_HEADER not in build_task_prompt(self.task)

    def test_the_line_goes_once_the_resumed_run_records_its_own_attempt(self) -> None:
        _outcome_failure(self.task, _checkpointed(), phase="coding")
        TaskAttempt.objects.create(task=self.task, exit_code=1, error="result_error: the model API answered 500")
        self.task.refresh_from_db()

        assert CHECKPOINT_CARRYOVER_HEADER not in build_task_prompt(self.task)

    def test_a_park_before_the_next_dispatch_keeps_the_line(self) -> None:
        _outcome_failure(self.task, _checkpointed(), phase="coding")
        record_park(self.task, reason="limit_parked: every lane is exhausted", not_before=timezone.now())
        self.task.refresh_from_db()

        assert CHECKPOINT_CARRYOVER_HEADER in build_task_prompt(self.task)

    def test_another_kind_of_park_carries_nothing(self) -> None:
        TaskAttempt.objects.create(task=self.task, exit_code=1, error="limit_parked: usage window full")

        assert CHECKPOINT_CARRYOVER_HEADER not in build_task_prompt(self.task)


_WINDOW_TOKENS = 200_000
_SERVED_MODEL = "claude-opus-5-5"


def _paused(*, context_tokens: int, window_tokens: int = _WINDOW_TOKENS) -> HarnessOutcome:
    return HarnessOutcome(
        agent_text="half-way through the change",
        result_message=result_message(
            session_id=_SESSION,
            subtype="error_during_execution",
            is_error=True,
            num_turns=209,
            usage={"input_tokens": 900, "output_tokens": 300},
            model_usage={_SERVED_MODEL: {"inputTokens": 900, "outputTokens": 300, "contextWindow": window_tokens}},
        ),
        stuck_reason="operator pause",
        paused=True,
        context_tokens=context_tokens,
    )


class TestTheBriefAfterAnOperatorPause(TestCase):
    """A pause keeps the conversation; a run that cannot go on in it starts fresh and must find its work."""

    def setUp(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/421")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        self.task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)
        self.task.claim(claimed_by="worker-A", lease_seconds=900)
        IssuedSession.objects.create(session_id=_SESSION, task=self.task)

    def _pause_and_resume(self, outcome: HarnessOutcome) -> str:
        _outcome_failure(self.task, outcome, phase="coding")
        assert release_operator_pause(self.task)
        self.task.refresh_from_db()
        return build_task_prompt(self.task)

    def test_a_long_run_that_fits_its_window_resumes_its_own_conversation(self) -> None:
        prompt = self._pause_and_resume(_paused(context_tokens=_WINDOW_TOKENS - 10_000))

        assert self.task.session_continuation == Task.SessionContinuation.SELF
        assert resume_session_id(self.task) == _SESSION
        assert OPERATOR_PAUSE_CARRYOVER_HEADER in prompt

    def test_a_late_exit_does_not_replace_the_session_the_operator_resumes(self) -> None:
        stale = Task.objects.get(pk=self.task.pk)
        _outcome_failure(self.task, _paused(context_tokens=4096), phase="coding")
        late = HarnessOutcome(agent_text="", result_message=None, stuck_reason="lease lost", lease_lost=True)
        _outcome_failure(stale, late, phase="coding")
        assert release_operator_pause(self.task)
        self.task.refresh_from_db()
        assert resume_session_id(self.task) == _SESSION

    def test_a_run_whose_conversation_filled_its_window_is_pointed_at_the_checkout(self) -> None:
        prompt = self._pause_and_resume(_paused(context_tokens=_WINDOW_TOKENS + 1_000))

        assert self.task.session_continuation == Task.SessionContinuation.FRESH
        assert OPERATOR_PAUSE_CARRYOVER_HEADER in prompt
        assert "git status" in prompt
        assert CHECKPOINT_CARRYOVER_HEADER not in prompt

    def test_the_line_goes_once_the_resumed_run_records_its_own_attempt(self) -> None:
        self._pause_and_resume(_paused(context_tokens=60_000))
        TaskAttempt.objects.create(task=self.task, exit_code=1, error="result_error: the model API answered 500")

        assert OPERATOR_PAUSE_CARRYOVER_HEADER not in build_task_prompt(self.task)


class TestTheBriefAfterALapsedLease(TestCase):
    def test_a_run_requeued_for_its_lapsed_lease_is_pointed_at_the_checkout(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/422")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)
        TaskAttempt.objects.create(task=task, exit_code=1, error=f"{LEASE_LAPSED_PREFIX}http 401 after the lease ended")

        assert LEASE_LAPSE_CARRYOVER_HEADER in build_task_prompt(task)


def test_each_carryover_header_is_written_in_one_module_only() -> None:
    headers = (CHECKPOINT_CARRYOVER_HEADER, OPERATOR_PAUSE_CARRYOVER_HEADER, LEASE_LAPSE_CARRYOVER_HEADER)
    source = Path(teatree.__file__).parent
    writers = {
        header: sorted(
            str(path.relative_to(source)) for path in source.rglob("*.py") if header in path.read_text(encoding="utf-8")
        )
        for header in headers
    }

    assert all(files == ["agents/checkpoint_carryover.py"] for files in writers.values()), writers
