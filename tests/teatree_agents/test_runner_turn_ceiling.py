"""The headless per-run TURN ceiling: armed for every phase but coordinating, loud at the cap.

Cache-read cost on the agent lane is ``turns x context_size``, and the SDK
option that bounds the first factor was pinned to ``0`` — unlimited — so nothing
stopped one dispatch from re-reading a near-full context hundreds of times. These
pin the properties that make the cap safe to arm: it is a fixed value in code, a
coordinating run (whose conversation outlives any turn count) is exempt, and a run
that reaches it is recorded FAILED with a reason that NAMES the ceiling **and**
escalated to the owner — never a silent truncation.
"""

from types import SimpleNamespace
from unittest.mock import patch

from claude_agent_sdk import ResultMessage
from django.test import TestCase

from teatree.agents._runner_options import AGENT_MAX_TURNS, SpawnOverrides, _build_options, agent_max_turns
from teatree.agents.runner import _outcome_failure, _turn_ceiling
from teatree.agents.runner_truncation import (
    TURN_CEILING_SUBTYPE,
    alert_owner_max_turns_truncation,
    is_max_turns_truncation,
    max_turns_failure_reason,
)
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.task_failure_taxonomy import RecoveryStrategy, classify_failure, recovery_strategy
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import register_owner_aliases


def _result(subtype: str, *, num_turns: int = 250) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1,
        duration_api_ms=1,
        is_error=subtype != "success",
        num_turns=num_turns,
        session_id="s1",
    )


class _Dispatch(TestCase):
    def _task(self, phase: str = "coding") -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(ticket=ticket, session=session, phase=phase)


class TestTheCeilingIsFixedAndArmed(_Dispatch):
    def test_every_phase_but_coordinating_is_capped_at_a_thousand_turns(self) -> None:
        assert AGENT_MAX_TURNS == 1000
        assert {phase: agent_max_turns(phase) for phase in ("coding", "planning", "shipping", "")} == dict.fromkeys(
            ("coding", "planning", "shipping", ""), 1000
        )

    def test_a_coordinating_run_is_never_capped(self) -> None:
        assert agent_max_turns("coordinating") == 0


class TestTheCeilingReachesTheSpawn(_Dispatch):
    def test_the_default_dispatch_is_bounded(self) -> None:
        options = _build_options(self._task(), "ctx", phase="coding", skills=[])
        assert options.max_turns == AGENT_MAX_TURNS

    def test_a_coordinating_spawn_is_left_uncapped(self) -> None:
        options = _build_options(self._task("coordinating"), "ctx", phase="coordinating", skills=[])
        assert options.max_turns == 0


class TestTheDecisionModelReadsEachSpawnBesideItsTier(_Dispatch):
    def test_a_task_on_his_own_repository_is_read_with_its_phase_and_goal_and_anothers_never_is(self) -> None:
        register_owner_aliases("acme")
        lead = "A task about to run:"
        own, other = self._task(), self._task()
        Ticket.objects.filter(pk=own.ticket_id).update(issue_url="https://gitlab.com/acme/app/-/issues/1")
        Ticket.objects.filter(pk=other.ticket_id).update(issue_url="https://gitlab.com/company/app/-/issues/2")
        Task.objects.filter(pk__in=(own.pk, other.pk)).update(execution_reason="Rename the settings module")
        own.refresh_from_db()
        other.refresh_from_db()

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            for task in (own, other):
                _build_options(task, "ctx", phase="coding", skills=[])

        assert [body["state"] for body in model.bodies if body["state"].startswith(lead)] == [
            f"{lead}\nPhase: coding\nRename the settings module"
        ]
        assert [row["used"] for row in recorded_rows() if row["kind"] == "execution_tier"] == ["rule"]


class TestTheCeilingStaysOnItsOwnLane(_Dispatch):
    """``max_turns`` is not lane-neutral, so the ceiling is only pinned where it belongs.

    The neutral ``HarnessOptions`` adapter reads a positive ``max_turns`` as the CALLER's
    explicit cap and lets it WIN over a backend's own per-run limit. A ceiling chosen for
    the ``claude_sdk`` CLI lane therefore silently replaces the ``pydantic_ai`` lane's
    ``PYDANTIC_AI_REQUEST_LIMIT`` if it is handed to it — a cap set for one lane deciding
    another lane's budget.
    """

    def test_the_cli_spawning_backend_gets_the_ceiling(self) -> None:
        assert _turn_ceiling(_FakeHarness(spawns_cli_child=True), "coding") == AGENT_MAX_TURNS

    def test_a_backend_with_its_own_limit_is_left_alone(self) -> None:
        assert _turn_ceiling(_FakeHarness(spawns_cli_child=False), "coding") == 0

    def test_the_builder_pins_exactly_what_the_driver_names(self) -> None:
        options = _build_options(
            self._task(), "ctx", phase="coding", skills=[], overrides=SpawnOverrides(turn_ceiling=0)
        )
        assert options.max_turns == 0


class TestReachingTheCeilingIsVisible(_Dispatch):
    def test_the_cap_subtype_is_recognised(self) -> None:
        assert is_max_turns_truncation(_result(TURN_CEILING_SUBTYPE)) is True
        assert is_max_turns_truncation(_result("success")) is False
        assert is_max_turns_truncation(None) is False

    def test_a_capped_run_is_recorded_failed_naming_the_ceiling(self) -> None:
        task = self._task()
        with patch("teatree.agents.runner_outcomes.alert_owner_max_turns_truncation"):
            attempt = _outcome_failure(task, _harness_outcome(_result(TURN_CEILING_SUBTYPE)), phase="coding")
        assert attempt is not None
        assert attempt.exit_code == 1
        assert attempt.task_id == task.pk
        assert "turn ceiling" in attempt.error
        assert TURN_CEILING_SUBTYPE in attempt.error
        assert TaskAttempt.objects.filter(pk=attempt.pk).exists()

    def test_a_capped_run_escalates_to_the_owner(self) -> None:
        task = self._task()
        with patch("teatree.agents.runner_truncation.notify_user", return_value=True) as notify:
            _outcome_failure(task, _harness_outcome(_result(TURN_CEILING_SUBTYPE)), phase="coding")
        notify.assert_called_once()
        kwargs = notify.call_args.kwargs
        assert kwargs["audience"] is NotifyAudience.ADMIN_ESCALATION
        assert kwargs["idempotency_key"] == f"max-turns-truncation:{task.pk}:coding"

    def test_the_cap_is_not_laundered_into_a_transient_auto_requeue(self) -> None:
        # A turn ceiling is a DELIBERATE bound, not an infrastructure interruption.
        # Recorded under the generic ``result_error:`` prefix it would classify as a
        # RETRY kind and be auto-requeued straight back into the same ceiling; the named
        # reason keeps it deterministic, so the repair sweep escalates it durably instead
        # of silently re-spending the run.
        task = self._task()
        with patch("teatree.agents.runner_outcomes.alert_owner_max_turns_truncation"):
            attempt = _outcome_failure(task, _harness_outcome(_result(TURN_CEILING_SUBTYPE)), phase="coding")
        assert attempt is not None
        assert recovery_strategy(classify_failure(attempt.error)) is not RecoveryStrategy.RETRY

    def test_the_reason_names_the_turns_the_run_took(self) -> None:
        reason = max_turns_failure_reason(_result(TURN_CEILING_SUBTYPE, num_turns=311))
        assert "311 turns" in reason

    def test_the_owner_alert_never_masks_the_recorded_failure(self) -> None:
        # Best-effort egress: a broken notification must not swallow the FAILED record.
        task = self._task()
        with patch("teatree.agents.runner_truncation.notify_user", side_effect=RuntimeError):
            alert_owner_max_turns_truncation(task, phase="coding", message=_result(TURN_CEILING_SUBTYPE))

    def test_a_healthy_run_neither_fails_nor_escalates(self) -> None:
        task = self._task()
        with patch("teatree.agents.runner_truncation.notify_user", return_value=True) as notify:
            assert _outcome_failure(task, _harness_outcome(_result("success")), phase="coding") is None
        notify.assert_not_called()


class _FakeHarness:
    """The narrow slice of the harness protocol the ceiling resolver reads."""

    def __init__(self, *, spawns_cli_child: bool) -> None:
        self.capabilities = SimpleNamespace(spawns_cli_child=spawns_cli_child)


def _harness_outcome(message: ResultMessage):
    from teatree.agents.runner import HarnessOutcome

    return HarnessOutcome(agent_text="", result_message=message, stuck_reason=None)
