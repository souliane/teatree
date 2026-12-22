from unittest.mock import patch

from django.test import TestCase

from teatree.agents.model_pin_guard import effective_model, model_pin_refusal
from teatree.agents.model_tiering import SpawnModelSelection
from teatree.agents.runner import _resolve_backend_or_failure
from teatree.config.agent_spawn import resolve_agent_config
from teatree.config.model_pin import pin_violation
from teatree.config.registries import phase_models
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.waiting_item import WaitingItem
from tests._control_store import bound_control_store


class TestModelPinGuard(TestCase):
    def test_a_pinned_model_is_not_refused_and_raises_no_alert(self) -> None:
        assert model_pin_refusal("claude-sonnet-5-5") is None
        assert WaitingItem.objects.count() == 0

    def test_an_unpinned_model_is_refused_before_any_turn_and_the_owner_hears_once(self) -> None:
        first = model_pin_refusal("claude-sonnet-5")
        second = model_pin_refusal("claude-sonnet-5")

        assert first is not None
        assert first == second
        assert "before any turn was billed" in first
        item = WaitingItem.objects.open().get()
        assert "claude-sonnet-5" in item.text
        assert "Fix the tier or phase model setting" in item.text

    def test_a_different_violation_is_a_second_line_not_a_repeat(self) -> None:
        model_pin_refusal("claude-sonnet-5")
        model_pin_refusal("sonnet")

        assert WaitingItem.objects.open().count() == 2


class TestTheRunnerRefusesAnUnpinnedRoute(TestCase):
    def _task(self) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def test_an_unpinned_resolved_model_records_a_failed_attempt_and_never_reaches_the_harness(self) -> None:
        task = self._task()
        drifted = type("Dispatch", (), {"model": "claude-sonnet-5"})()

        with patch("teatree.agents.runner.resolve_dispatch_harness", return_value=drifted):
            outcome = _resolve_backend_or_failure(task, phase="coding", skills=[])

        assert isinstance(outcome, TaskAttempt)
        assert "model pin" in (outcome.error or "")
        assert WaitingItem.objects.open().count() == 1

    def test_a_pinned_resolved_model_passes_through_untouched(self) -> None:
        task = self._task()
        pinned = type("Dispatch", (), {"model": "claude-sonnet-5-5"})()

        with patch("teatree.agents.runner.resolve_dispatch_harness", return_value=pinned):
            outcome = _resolve_backend_or_failure(task, phase="coding", skills=[])

        assert outcome is pinned


class TestEverySpawnModelPathIsPinned(TestCase):
    """The tier, phase, skill-floor and honesty settings all resolve into the spawn model the pin must judge."""

    def setUp(self) -> None:
        self._store = bound_control_store(self)

    def _resolve(self, phase: str, skills: list[str] | None = None) -> object:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        return _resolve_backend_or_failure(task, phase=phase, skills=skills or [])

    def _assert_refused(self, outcome: object, fragment: str) -> None:
        assert isinstance(outcome, TaskAttempt), outcome
        assert "model pin" in (outcome.error or "")
        assert fragment in (outcome.error or "")

    def test_the_shipped_defaults_run_in_every_phase(self) -> None:
        for phase in phase_models():
            assert not isinstance(self._resolve(phase), TaskAttempt), phase

    def test_a_tier_override_to_an_alias_is_refused(self) -> None:
        self._store.set_setting("agent_tier_models", {"frontier": "opus"})
        self._assert_refused(self._resolve("planning"), "`opus`")

    def test_a_tier_override_to_an_older_generation_is_refused(self) -> None:
        self._store.set_setting("agent_tier_models", {"balanced": "claude-haiku-4-5"})
        self._assert_refused(self._resolve("testing"), "claude-haiku-4-5")

    def test_a_phase_override_to_an_unversioned_id_is_refused(self) -> None:
        self._store.set_setting("agent_stage_models", {"coding": {"model": "claude-sonnet-5"}})
        self._assert_refused(self._resolve("coding"), "claude-sonnet-5")

    def test_a_skill_floor_that_raises_the_model_to_an_alias_is_refused(self) -> None:
        self._store.set_setting("agent_skill_models", {"code": [{"floor": "opus"}]})
        self._assert_refused(self._resolve("testing", skills=["code"]), "`opus`")

    def test_an_honesty_escalation_to_an_alias_is_refused(self) -> None:
        self._store.set_setting("agent_honesty_model", "opus")
        with patch("teatree.agents.model_tiering._honesty_escalation_active", return_value=True):
            self._assert_refused(self._resolve("testing"), "`opus`")

    def test_the_shipped_honesty_model_is_a_pinned_id_once_resolved(self) -> None:
        with patch("teatree.agents.model_tiering._honesty_escalation_active", return_value=True):
            outcome = self._resolve("testing")
        assert not isinstance(outcome, TaskAttempt)
        assert pin_violation(effective_model(outcome)) is None
        assert resolve_agent_config().honesty_model == "frontier"


class TestTheEffectiveModelOfADispatch:
    def test_an_explicit_route_model_wins(self) -> None:
        dispatch = type("D", (), {"model": "claude-sonnet-5-5", "spawn_selection": SpawnModelSelection("x", None)})()
        assert effective_model(dispatch) == "claude-sonnet-5-5"

    def test_the_spawn_selection_is_judged_when_the_route_names_no_model(self) -> None:
        dispatch = type("D", (), {"model": None, "spawn_selection": SpawnModelSelection("opus", "frontier")})()
        assert effective_model(dispatch) == "opus"

    def test_a_dispatch_that_pins_nothing_is_not_judged(self) -> None:
        assert effective_model(type("D", (), {"model": None, "spawn_selection": None})()) is None
