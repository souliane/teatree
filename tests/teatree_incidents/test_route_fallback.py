import json
import os
from datetime import datetime
from typing import ClassVar
from unittest.mock import patch

import httpx
import pytest
from django.test import TransactionTestCase

from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import (
    DispatchHarness,
    SkillRouteSelection,
    _skill_route_selection,
    resolve_dispatch_harness,
)
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, NoAvailableHarnessError
from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.agents.runner import run_agent
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind
from teatree.core.models import Task, TaskAttempt
from teatree.core.repair_loop import max_phase_iterations
from teatree.incidents.route_fallback import RouteSweep, failed_route_candidates, route_sweep
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.types import SkillMetadata
from tests._repeat_window_kit import before_the_repeat_window
from tests._routed_dispatch_kit import (
    PHASE,
    ROUTE_SKILL,
    ScriptedHarness,
    admit_route_fallback_loop,
    finished_run,
    install_skill_root,
    new_planned_task,
    register_fake_harness,
    route_entries,
    use_config_db,
)

SECOND = "second_like_363"
CLAUDE = "claude_like_363"
SOLO_SKILL = "solo-skill"
ROUTES = {
    ROUTE_SKILL: (AgentRouteCandidate(SECOND, "gpt-6.1-sol"), AgentRouteCandidate(CLAUDE, "claude-opus-5-5")),
    SOLO_SKILL: (AgentRouteCandidate(CLAUDE, "claude-opus-5-5"),),
}
WORK_REFUSED = "landing_unverified: work never landed"
OTHER_WORK_REFUSED = "landing_unverified: HEAD has not advanced past the base"
ENVELOPE_REPLY = json.dumps({"summary": "fallback done"})
PROSE_REPLY = "I looked at it and have nothing structured to report."
OUTAGE = "outage_death: provider unavailable"
KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"
SECOND_CANNOT_WRITE = "phase 'debugging' second_like cannot enforce container read-only denials"
CLAUDE_UNAVAILABLE = "claude window is active"
REFUSED_OWNER_CARD = validate_result_keys(
    {
        "user_input_kind": "architecture",
        "user_input_reason": "Should the bump wait for the fix?",
        "user_input_checked": ["a fact."] * 5,
        "user_input_card": {"why": "It matters.", "blocker": "It blocks.", "options": []},
    }
)


# TransactionTestCase: run_agent samples usage on a worker thread that a TestCase transaction locks out
class _RouteFallbackCase(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        self.built: list[str] = []
        self.replies: dict[str, str] = {}
        self.refusals: dict[str, str] = {}
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        for name in (SECOND, CLAUDE):
            register_fake_harness(
                self,
                HarnessSpec(
                    name=name,
                    factory=self._build,
                    capabilities=HarnessCapabilities(),
                    allows_provider=False,
                    unavailable_reason=lambda _context, name=name: self.refusals.get(name),
                ),
            )
        use_config_db(self, {skill: route_entries(route) for skill, route in ROUTES.items()})
        install_skill_root(self)
        admit_route_fallback_loop()
        self.task = self._new_task()

    def _build(self, context: HarnessBuildContext) -> ScriptedHarness:
        self.built.append(context.model)
        return ScriptedHarness(HarnessCapabilities(), finished_run(self.replies.get(context.model, ENVELOPE_REPLY)))

    _new_task = staticmethod(new_planned_task)

    def _failed_attempt(
        self,
        error: str,
        *,
        candidate: int | None,
        skill: str = ROUTE_SKILL,
        task: Task | None = None,
        ended_at: datetime | None = None,
    ) -> TaskAttempt:
        route = ROUTES[skill][candidate] if candidate is not None else None
        return TaskAttempt.objects.create(
            task=task or self.task,
            exit_code=1,
            error=error,
            ended_at=ended_at,
            selected_harness=route.harness if route else "",
            selected_model=route.model if route else "",
            route_candidate_index=candidate,
            route_source_skill=skill if route else "",
        )

    def _refused_twice_on_the_first_candidate(self) -> TaskAttempt:
        """Two identical refusals stall the sweep; the older is outside the window, so the kind's bound is unspent."""
        self._failed_attempt(WORK_REFUSED, candidate=0, ended_at=before_the_repeat_window())
        return self._failed_attempt(WORK_REFUSED, candidate=0)

    def _fail_task(self) -> None:
        latest = self.task.attempts.order_by("-pk").first()
        assert latest is not None
        self.task.fail(reason=latest.error, by_holder=True)

    def _dispatch(self, task: Task | None = None, *, skill: str = ROUTE_SKILL) -> DispatchHarness:
        return resolve_dispatch_harness(task or self.task, phase=PHASE, skills=[skill])

    def _status(self) -> str:
        return Task.objects.get(pk=self.task.pk).status


class TestRouteFallback(_RouteFallbackCase):
    def test_work_refusal_moves_the_task_to_the_next_candidate_and_names_the_attempt(self) -> None:
        refused = self._failed_attempt(WORK_REFUSED, candidate=0)

        dispatch = self._dispatch()

        assert dispatch.route_candidate_index == 1
        assert f"attempt {refused.pk} failed on this candidate" in str(dispatch.rejected[-1])

    def test_work_refusal_on_another_task_does_not_exclude_the_candidate(self) -> None:
        self._failed_attempt(WORK_REFUSED, candidate=0)

        assert self._dispatch(self._new_task()).route_candidate_index == 0

    def test_outage_does_not_exclude_its_candidate(self) -> None:
        self._failed_attempt(OUTAGE, candidate=0)

        assert self._dispatch().route_candidate_index == 0

    def test_a_context_exhaustion_moves_the_task_to_the_next_candidate(self) -> None:
        exhausted = self._failed_attempt(
            "result_error: compaction_blocked: the transcript has no room left", candidate=0
        )

        dispatch = self._dispatch()

        assert dispatch.route_candidate_index == 1
        assert f"attempt {exhausted.pk} failed on this candidate" in str(dispatch.rejected[-1])

    def test_a_candidate_that_refused_the_dispatch_before_it_opened_is_not_retried_for_the_task(self) -> None:
        refused = self._failed_attempt(
            "harness_refused: a harness that spawns no CLI child cannot carry a run's bridge grant into its shell",
            candidate=0,
        )

        dispatch = self._dispatch()

        assert dispatch.route_candidate_index == 1
        assert f"attempt {refused.pk} failed on this candidate" in str(dispatch.rejected[-1])

    def test_a_locked_database_does_not_exclude_its_candidate(self) -> None:
        """Another candidate meets the same lock; the retry waits it out instead."""
        self._failed_attempt(
            "Traceback (most recent call last):\n"
            "django.db.utils.OperationalError: canceling statement due to lock timeout",
            candidate=0,
        )

        assert self._dispatch().route_candidate_index == 0

    def test_no_candidate_runs_twice_once_every_candidate_has_failed_the_task(self) -> None:
        first = self._failed_attempt(WORK_REFUSED, candidate=0)
        second = self._failed_attempt(WORK_REFUSED, candidate=1)

        with pytest.raises(NoAvailableHarnessError) as raised:
            self._dispatch()

        assert f"attempt {first.pk} failed on this candidate" in str(raised.value)
        assert f"attempt {second.pk} failed on this candidate" in str(raised.value)

    def test_a_failed_candidate_is_retried_when_the_other_cannot_be_selected_for_the_phase(self) -> None:
        self.refusals[SECOND] = SECOND_CANNOT_WRITE
        self._failed_attempt(WORK_REFUSED, candidate=1)

        dispatch = self._dispatch()

        assert dispatch.route_candidate_index == 1
        assert str(dispatch.rejected[-1]) == f"{SECOND}: {SECOND_CANNOT_WRITE}"

    def test_the_earlier_failed_candidate_is_retried_when_the_later_one_cannot_be_selected(self) -> None:
        self.refusals[CLAUDE] = CLAUDE_UNAVAILABLE
        self._failed_attempt(WORK_REFUSED, candidate=0)

        assert self._dispatch().route_candidate_index == 0

    def test_route_work_failure_reopens_its_task_past_the_budget_halt(self) -> None:
        self._refused_twice_on_the_first_candidate()
        self._fail_task()

        assert requeue_transient_failed() == 1
        assert self._status() == Task.Status.PENDING

    def test_route_probe_sends_http_before_the_guarded_write_window(self) -> None:
        self._refused_twice_on_the_first_candidate()
        self._fail_task()
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:

            def select(
                context: HarnessBuildContext, *, skills: list[str], phase_candidates: list[str]
            ) -> SkillRouteSelection | None:
                client.get("https://example.invalid/route")
                return _skill_route_selection(context, skills=skills, phase_candidates=phase_candidates)

            with (
                patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"),
                patch("teatree.agents.harness_dispatch._skill_route_selection", side_effect=select),
            ):
                assert requeue_transient_failed() == 1
        assert self._status() == Task.Status.PENDING
        assert len(requests) == 1

    def test_a_route_probe_error_cannot_prevent_parking_on_a_live_successor(self) -> None:
        self._failed_attempt(WORK_REFUSED, candidate=0)
        self._fail_task()
        Task.objects.create(ticket=self.task.ticket, session=self.task.session, phase=self.task.phase)
        with patch(
            "teatree.agents.harness_dispatch._skill_route_selection",
            side_effect=httpx.ConnectError("route unavailable"),
        ):
            assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert "[superseded-parked]" in self.task.execution_reason

    def test_repeated_failures_on_the_only_selectable_candidate_are_halted_by_the_budget(self) -> None:
        self.refusals[SECOND] = SECOND_CANNOT_WRITE
        for _ in range(2):
            self._failed_attempt(WORK_REFUSED, candidate=1)
        self._fail_task()

        assert requeue_transient_failed() == 0
        assert self._status() == Task.Status.FAILED

    def test_a_failure_when_no_candidate_can_be_selected_is_left_to_the_budget(self) -> None:
        self.refusals |= {SECOND: SECOND_CANNOT_WRITE, CLAUDE: CLAUDE_UNAVAILABLE}
        self._failed_attempt(WORK_REFUSED, candidate=1)
        self._fail_task()

        assert requeue_transient_failed() == 1
        assert self._status() == Task.Status.PENDING

    def test_failure_with_no_route_candidate_is_still_halted_by_the_budget(self) -> None:
        for _ in range(2):
            self._failed_attempt(WORK_REFUSED, candidate=None)
        self._fail_task()

        assert requeue_transient_failed() == 0
        assert self._status() == Task.Status.FAILED

    def test_a_task_every_candidate_failed_is_left_failed_and_escalated_by_the_sweep(self) -> None:
        self._failed_attempt(WORK_REFUSED, candidate=0)
        self._failed_attempt(OTHER_WORK_REFUSED, candidate=1)
        self._fail_task()

        assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert HALT_STAMP in self.task.execution_reason

    def test_a_task_failed_by_a_third_party_is_not_reopened_on_an_older_attempts_route_failure(self) -> None:
        for _ in range(2):
            self._failed_attempt(WORK_REFUSED, candidate=0)
        self.task.fail(reason="agent_abandoned: gave up without a reason", by_holder=False)

        assert requeue_transient_failed() == 0
        assert self._status() == Task.Status.FAILED

    def test_failures_on_a_single_candidate_route_are_still_halted_by_the_budget(self) -> None:
        for _ in range(2):
            self._failed_attempt(WORK_REFUSED, candidate=0, skill=SOLO_SKILL)
        self._fail_task()

        assert requeue_transient_failed() == 0
        assert self._status() == Task.Status.FAILED

    def test_first_failure_on_a_single_candidate_route_is_retried_within_the_budget(self) -> None:
        self._failed_attempt(WORK_REFUSED, candidate=0, skill=SOLO_SKILL)
        self._fail_task()

        assert requeue_transient_failed() == 1
        assert self._status() == Task.Status.PENDING

    def test_outage_failures_past_the_cap_are_still_halted_by_the_budget(self) -> None:
        for _ in range(max_phase_iterations()):
            self._failed_attempt(OUTAGE, candidate=0)
        self._fail_task()

        assert requeue_transient_failed() == 0
        assert self._status() == Task.Status.FAILED

    def test_refused_task_runs_on_the_next_candidate_after_the_sweep_reopens_it(self) -> None:
        newest_refusal = self._refused_twice_on_the_first_candidate()
        self._fail_task()
        assert requeue_transient_failed() == 1
        self.task.refresh_from_db()

        attempt = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())

        assert self.built == ["claude-opus-5-5"]
        assert attempt.task_id == self.task.pk
        assert attempt.route_candidate_index == 1
        assert f"attempt {newest_refusal.pk} failed on this candidate" in attempt.fallback_reason

    def test_a_refused_owner_card_is_corrected_on_its_own_candidate_not_moved_to_the_next(self) -> None:
        assert "5 checked facts" in REFUSED_OWNER_CARD
        attempt = self._failed_attempt(REFUSED_OWNER_CARD, candidate=0)
        self._fail_task()

        assert route_sweep(self.task, attempt, _skill_route_selection) is None
        assert requeue_transient_failed() == 1

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert "5 checked facts" in self.task.execution_reason
        assert self._dispatch().route_candidate_index == 0

    def test_a_result_with_unexpected_keys_still_moves_to_the_next_candidate(self) -> None:
        attempt = self._failed_attempt("Agent result contains unexpected keys: bogus", candidate=0)
        self._fail_task()

        assert route_sweep(self.task, attempt, _skill_route_selection) == RouteSweep(reopen=True)
        assert requeue_transient_failed() == 1

        assert self._dispatch().route_candidate_index == 1

    def test_a_task_every_candidate_failed_ends_without_a_harness_and_the_sweep_leaves_it(self) -> None:
        self.replies = {"gpt-6.1-sol": PROSE_REPLY, "claude-opus-5-5": PROSE_REPLY}
        first = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())
        assert first.route_candidate_index == 0
        assert requeue_transient_failed() == 1
        self.task.refresh_from_db()
        second = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())
        assert second.route_candidate_index == 1

        assert requeue_transient_failed() == 0
        assert HALT_STAMP in Task.objects.get(pk=self.task.pk).execution_reason
        triage = Task.objects.exclude(pk=self.task.pk).get(ticket=self.task.ticket, phase=PHASE)
        Task.objects.filter(pk=triage.pk).update(status=Task.Status.COMPLETED)
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING)
        self.task.refresh_from_db()
        third = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())

        assert self.built == ["gpt-6.1-sol", "claude-opus-5-5"]
        assert "No available harness among the candidates" in third.error
        assert f"attempt {first.pk} failed on this candidate" in third.error
        assert f"attempt {second.pk} failed on this candidate" in third.error


class TestARunKilledFromOutsideKeepsItsCandidate(_RouteFallbackCase):
    def test_a_run_killed_from_outside_keeps_its_candidate_and_is_reopened_on_it(self) -> None:
        attempt = self._failed_attempt(KILLED, candidate=0)
        self._fail_task()

        assert failed_route_candidates(self.task, ROUTES[ROUTE_SKILL]) == {}
        assert route_sweep(self.task, attempt, _skill_route_selection) is None
        assert requeue_transient_failed() == 1
        assert self._dispatch().route_candidate_index == 0

    def test_a_kill_stored_under_the_older_crash_kind_is_no_candidate_fault_either(self) -> None:
        attempt = self._failed_attempt(KILLED, candidate=0)
        TaskAttempt.objects.filter(pk=attempt.pk).update(failure_kind=FailureKind.HARNESS_CRASH)
        attempt.refresh_from_db()
        self._fail_task()

        assert failed_route_candidates(self.task, ROUTES[ROUTE_SKILL]) == {}
        assert route_sweep(self.task, attempt, _skill_route_selection) is None
