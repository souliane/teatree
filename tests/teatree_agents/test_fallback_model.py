"""Capacity-exhaustion ``fallback_model`` — the ladder resolver + the Lane-A wiring.

``resolve_fallback_model`` uses a distinct next model when the catalog provides
one: the shipped frontier model degrades to the balanced one, and the balanced model to none.
"""

from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.model_tiering import resolve_fallback_model, resolve_tier, tier_models
from teatree.config.registries import COLD_SETTINGS
from teatree.core.models import Session, Task, Ticket


class TestResolveFallbackModel:
    def test_the_shipped_frontier_model_degrades_to_the_balanced_model(self) -> None:
        assert resolve_fallback_model(tier_models()["frontier"]) == resolve_tier("balanced")

    def test_distinct_frontier_degrades_to_balanced(self) -> None:
        defaults = cast("dict[str, str]", COLD_SETTINGS["agent_tier_models"].default)
        with patch.dict(defaults, {"frontier": "claude-opus-4-8"}):
            assert resolve_fallback_model(tier_models()["frontier"]) == resolve_tier("balanced")

    def test_the_balanced_model_never_degrades_to_the_cheap_one(self) -> None:
        assert resolve_fallback_model(tier_models()["balanced"]) is None

    def test_cheapest_rung_has_no_fallback(self) -> None:
        assert resolve_fallback_model(tier_models()["cheap"]) is None

    def test_family_short_name_is_recognised(self) -> None:
        # A bare family short-name (not the dated id) still resolves its tier.
        assert resolve_fallback_model("opus") == resolve_tier("balanced")

    def test_unknown_pin_gets_no_guessed_fallback(self) -> None:
        assert resolve_fallback_model("vendor/some-model") is None

    def test_inherited_default_has_no_fallback(self) -> None:
        assert resolve_fallback_model(None) is None


class TestBuildOptionsFallbackWiring(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = Ticket.objects.create()

    def _options_for(self, phase: str):
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session)
        return _build_options(task, "ctx", phase=phase, skills=[])

    def test_a_coding_run_has_no_fallback(self) -> None:
        options = self._options_for("coding")
        assert options.model == tier_models()["balanced"]
        assert options.fallback_model is None

    def test_a_frontier_phase_falls_back_to_the_balanced_model(self) -> None:
        options = self._options_for("planning")
        assert options.model == tier_models()["frontier"]
        assert options.fallback_model == tier_models()["balanced"]
