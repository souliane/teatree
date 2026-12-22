"""The session guard keeps the round ceiling and the decoy-credential stop; a run's reads change nothing else."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.agents import round_ceiling
from teatree.agents.round_ceiling import PUSHED_ROUND_CEILING
from teatree.agents.runner_outcomes import outcome_failure
from teatree.brief_fencing.untrusted_text import FencedRun
from teatree.core.models import Task
from teatree.ops.models import AgentRunProvenance
from tests._session_guard_fixtures import Call, ToolCallHarness, drive, guarded_task, owner_cards

_OWN_BRANCH = "103-fix-quoting"
_PUSH_OWN = f"git push origin {_OWN_BRANCH}"
_READ = ("Bash", {"command": "glab mr view 7 --comments"})


@pytest.mark.django_db(transaction=True)
class TestTheRoundCeilingStillHoldsUnderTheGuard:
    @staticmethod
    def _run_of_own_pushes(count: int, *, hooked: bool) -> tuple[Task, ToolCallHarness]:
        task = guarded_task()
        return task, ToolCallHarness([Call(*_READ), *[Call("Bash", {"command": _PUSH_OWN})] * count], hooked=hooked)

    def test_a_fourth_pushed_round_is_refused_as_the_ceiling_with_the_hook(self) -> None:
        task, harness = self._run_of_own_pushes(PUSHED_ROUND_CEILING + 1, hooked=True)

        outcome = drive(task, harness)

        assert harness.session is not None
        assert len(harness.session.ran) == 1 + PUSHED_ROUND_CEILING
        (refusal,) = harness.session.denied
        assert refusal.startswith(f"Round ceiling reached: this task has already pushed {PUSHED_ROUND_CEILING} rounds")
        assert outcome.round_handoff.startswith(f"this task has already pushed {PUSHED_ROUND_CEILING} rounds")
        assert owner_cards(task) == []

    def test_a_fourth_pushed_round_interrupts_a_hookless_lane_and_is_worded_as_the_ceiling(self) -> None:
        task, harness = self._run_of_own_pushes(PUSHED_ROUND_CEILING + 1, hooked=False)
        task.claim(claimed_by="guard-round", claimed_by_session="guard-round")

        outcome = drive(task, harness)
        attempt = outcome_failure(task, outcome, phase="shipping")

        assert harness.session is not None
        assert harness.session.interrupted
        assert f"at the start of round {PUSHED_ROUND_CEILING + 1}" in outcome.round_handoff
        assert attempt is not None
        assert attempt.error.startswith("limit_parked: round ceiling:")
        assert Task.objects.get(pk=task.pk).status == Task.Status.PENDING
        assert attempt.result.get("needs_user_input") is not True
        assert owner_cards(task) == []

    @pytest.mark.parametrize("hooked", [True, False])
    def test_a_round_started_past_the_work_ceiling_is_refused_as_the_ceiling(self, *, hooked: bool) -> None:
        task, harness = self._run_of_own_pushes(1, hooked=hooked)
        task.claim(claimed_by="guard-round", claimed_by_session="guard-round")

        with patch.object(round_ceiling, "WORK_CEILING_SECONDS", 0):
            outcome = drive(task, harness)

        assert harness.session is not None
        assert [call.tool_input["command"] for call in harness.session.ran[:1]] == [_READ[1]["command"]]
        if hooked:
            (refusal,) = harness.session.denied
            assert refusal.startswith("Round ceiling reached: this task has worked ")
        else:
            attempt = outcome_failure(task, outcome, phase="shipping")
            assert attempt is not None
            assert attempt.error.startswith("limit_parked: round ceiling: this task has worked ")
            assert Task.objects.get(pk=task.pk).status == Task.Status.PENDING
            assert attempt.result.get("needs_user_input") is not True
        assert owner_cards(task) == []


@pytest.mark.django_db
class TestABriefRecordedLaterKeepsACanaryRow:
    def test_a_brief_recorded_later_does_not_prune_a_canary_row_past_retention(self) -> None:
        old = timezone.now() - AgentRunProvenance.objects.RETENTION - timedelta(days=1)
        clean, canary = (guarded_task() for _ in range(2))
        AgentRunProvenance.objects.filter(task=clean).update(recorded_at=old)
        AgentRunProvenance.objects.filter(task=canary).update(recorded_at=old, canary_at=old)

        AgentRunProvenance.objects.record_brief(guarded_task(), FencedRun())

        assert set(AgentRunProvenance.objects.filter(task__in=[clean, canary]).values_list("task_id", flat=True)) == {
            canary.pk
        }
