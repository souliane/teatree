"""The escalation after the same failure twice names the error and another route."""

import os
from collections.abc import Mapping
from dataclasses import replace
from unittest.mock import patch

from django.db import ProgrammingError
from django.test import TestCase

from teatree.agents import harness_registry
from teatree.config import cold_reader
from teatree.core.models import ConfigSetting, TaskAttempt, Ticket
from teatree.started_tickets import recovery
from tests._control_store import bound_control_store
from tests.teatree_agents._route_fakes import register_stub_harnesses
from tests.teatree_started_tickets.test_started_tickets import (
    _fail_the_investigation,
    _failed,
    _outcome_of,
    _owner_questions,
    _started,
)

_ERROR = "test_widget_rollout failed: the rollout table is missing its migration"
_TWO_ROUTES = [{"harness": "harness-one", "model": "model-one"}, {"harness": "harness-two", "model": "model-two"}]


def _stalled(number: int, *, on_route: dict[str, str] | None = None) -> Ticket:
    ticket = _started(number, state=Ticket.State.CODED)
    for _ in range(2):
        task = _failed(ticket, "testing", error=_ERROR, hours_ago=0)
        TaskAttempt.objects.filter(task=task).update(**(on_route or {}))
    return ticket


class TestTheStallEscalationNamesTheErrorAndAnotherRoute(TestCase):
    def configure_routes(self) -> None:
        register_stub_harnesses(self, "harness-one", "harness-two")
        store = bound_control_store(self)
        store.set_setting("agent_stage_models", {"testing": {"harness": "inherit"}})
        store.set_setting("agent_skill_models", {"test": _TWO_ROUTES})

    def test_an_unregistered_route_is_reported_with_the_recovery_action(self) -> None:
        store = bound_control_store(self)
        store.set_setting("agent_skill_models", {"test": _TWO_ROUTES})
        store.set_setting("agent_stage_models", {"testing": {"harness": "inherit"}})
        outcome = _outcome_of(_stalled(904, on_route={"route_source_skill": "test"}))
        assert "not registered" in outcome.reason
        assert "recovery" in outcome.reason.lower()

    def test_a_pinned_phase_reports_why_its_otherwise_usable_route_cannot_run(self) -> None:
        register_stub_harnesses(self, "harness-two")
        bound_control_store(self).set_setting("agent_skill_models", {"test": [_TWO_ROUTES[1]]})
        outcome = _outcome_of(_stalled(905, on_route={"route_source_skill": "test"}))
        assert "pinned to harness" in outcome.reason
        assert "recovery" in outcome.reason.lower()

    def test_a_previously_failed_route_is_named_as_exhausted(self) -> None:
        self.configure_routes()
        ticket = _stalled(906, on_route={"route_source_skill": "test"})
        for attempt, route in zip(
            TaskAttempt.objects.filter(task__ticket=ticket).order_by("pk"), _TWO_ROUTES, strict=True
        ):
            TaskAttempt.objects.filter(pk=attempt.pk).update(
                selected_harness=route["harness"], selected_model=route["model"]
            )
        outcome = _outcome_of(ticket)
        assert "already failed" in outcome.reason
        assert "recovery" in outcome.reason.lower()

    def test_it_names_the_repeated_error_and_that_no_other_route_is_configured(self) -> None:
        outcome = _outcome_of(_stalled(901))

        assert outcome.kind == "halted"
        assert _ERROR in outcome.reason
        assert "No other route is configured for this step." in outcome.reason

    def test_it_names_the_configured_route_the_failing_one_is_not(self) -> None:
        self.configure_routes()
        on_route = {"route_source_skill": "test", "selected_harness": "harness-one", "selected_model": "model-one"}

        outcome = _outcome_of(_stalled(902, on_route=on_route))

        assert _ERROR in outcome.reason
        assert "Another route: harness-two model-two." in outcome.reason

    def test_an_unreadable_overlay_scope_leaves_the_route_unconfirmed(self) -> None:
        self.configure_routes()
        ticket = _stalled(908, on_route={"route_source_skill": "test"})

        with patch.object(ConfigSetting.objects, "named_overrides", side_effect=ProgrammingError("cannot read scope")):
            outcome = _outcome_of(ticket)

        assert "configured routes could not be read" in outcome.reason
        assert "overlay" in outcome.reason
        assert "Another route:" not in outcome.reason

    def test_an_unreadable_stage_choice_leaves_the_default_pair_unconfirmed(self) -> None:
        register_stub_harnesses(self, "harness-two")
        bound_control_store(self).set_setting("agent_stage_models", {"testing": {"harness": "inherit"}})
        ticket = _stalled(910, on_route={"selected_harness": "harness-one", "selected_model": "model-one"})
        ConfigSetting.objects.set_value("agent_harness", "harness-two", scope=ticket.overlay)
        read_confirmed = cold_reader.read_setting_confirmed

        def read(
            key: str, *, scope: str = "", env: Mapping[str, str] = os.environ, db_url: str | None = None
        ) -> cold_reader.SettingRead:
            if key == "agent_stage_models":
                return cold_reader.SettingRead(None, readable=False)
            return read_confirmed(key, scope=scope, env=env, db_url=db_url)

        with patch.object(cold_reader, "read_setting_confirmed", side_effect=read):
            outcome = _outcome_of(ticket)

        assert "could not be read" in outcome.reason
        assert "agent_stage_models" in outcome.reason

    def test_the_alternatives_refusal_does_not_change_the_original_recovery(self) -> None:
        self.configure_routes()
        spec = harness_registry.resolve_harness_spec("harness-two")
        unavailable = replace(spec, unavailable_reason=lambda _context: "permission denied")
        ticket = _stalled(
            909,
            on_route={"route_source_skill": "test", "selected_harness": "harness-one", "selected_model": "model-one"},
        )

        with patch.dict(harness_registry._REGISTRY, {"harness-two": unavailable}):
            outcome = _outcome_of(ticket)
            assert "permission denied" in outcome.reason
            assert outcome.action.startswith("investigating"), outcome.action
            _fail_the_investigation(ticket, error="the debug workspace was unavailable")
            _outcome_of(ticket)

        [card] = _owner_questions()
        assert "permission denied" in card.evidence["quoted"]
        assert recovery.question_cause(card) is None

    def test_the_admins_card_names_the_other_route(self) -> None:
        self.configure_routes()
        ticket = _stalled(
            903,
            on_route={"route_source_skill": "test", "selected_harness": "harness-one", "selected_model": "model-one"},
        )
        _outcome_of(ticket)
        _fail_the_investigation(ticket, error="the debug workspace was unavailable")

        _outcome_of(ticket)

        [card] = _owner_questions()
        quoted = card.evidence["quoted"]
        assert _ERROR in quoted
        assert "the debug workspace was unavailable" in quoted
        assert "Another route: harness-two model-two." in quoted
