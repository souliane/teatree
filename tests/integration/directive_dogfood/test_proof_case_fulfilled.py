"""Test A — the capstone journey: CAPTURED → FULFILLED on real components.

ONE FSM journey, an assertion per stage, driven end to end with the REAL settings
resolution, the owner's always-or-once question, recorder gate, baseline snapshot, ``ConfigSetting``
activation + resolver read-back, review-cap probe, ``no_collateral_regression``
fold, and ONE real ``run_acceptance_tests`` subprocess. This is the merge-blocking
proof that the natural-language-directive → clean self-modification capability works.
Kept ONE test so the nested-pytest cost is paid once per suite run.
"""

import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.config import get_effective_settings
from teatree.core.gates.directive_interpret_gate import record_returned_directive_interpretation
from teatree.core.models import DeferredQuestion, DirectiveDispatch, FactoryScoreSnapshot, Session, Task, Ticket
from teatree.core.models.directive import Directive, DirectiveError
from teatree.core.models.ticket_review_admission import (
    AUTOMATIC,
    ORIGIN_KEY,
    SLOT_DAY_KEY,
    _owner_today,
    daily_slot_open,
)
from teatree.loops.directive_loop.interpret import build_interpreter_contract
from tests._owner_channel import answer_on_slack, assert_a_plain_card
from tests.integration.directive_dogfood.exemplar import EXEMPLAR_ENVELOPE, PROOF_CASE_TEXT, SCOPE, SETTING_KEY, tick

#: The global ``timeout = 60`` budget is sized for a test that does not shell out.
#: This one spawns a NESTED pytest (stage 8's real ``run_acceptance_tests``): ~40s with
#: the box to itself, competing with every other xdist worker under ``-n auto``, so the
#: 60s budget expired mid-``subprocess.communicate``. It is load-sensitivity,
#: not a hang — the bound is widened for THIS test only, so the global default keeps
#: catching genuinely-slow tests everywhere else.
PROOF_CASE_TIMEOUT_SECONDS = 600


class TestProofCaseFulfilled(TestCase):
    @pytest.mark.timeout(PROOF_CASE_TIMEOUT_SECONDS)
    def test_captured_to_fulfilled_end_to_end(self) -> None:
        # Stage 1 — capture via the real CLI surface, verbatim, and the one question asked before anything is done.
        call_command("directive", "capture", PROOF_CASE_TEXT, scope=SCOPE)
        directive = Directive.objects.get()
        assert directive.state == Directive.State.CAPTURED
        assert directive.raw_text == PROOF_CASE_TEXT
        question = directive.ratify_question
        assert question is not None
        assert_a_plain_card(question, f"#{directive.pk}")
        assert tick().action == "pending"
        with pytest.raises(DirectiveError):
            directive.admit()
        answer_on_slack(question, "Always, for new work")

        # Stage 2 — the interpret dispatch is a real task on its own phase carrying the LIVE contract.
        assert tick().action == "interpret_dispatched"
        task = DirectiveDispatch.objects.get(directive=directive).task
        assert task is not None
        assert task.phase == "directive_interpreting"
        directive.refresh_from_db()
        assert task.execution_reason == build_interpreter_contract(directive)

        # Stage 3 — record the exemplar through the REAL recorder gate.
        assert record_returned_directive_interpretation(task, EXEMPLAR_ENVELOPE) == ""
        directive.refresh_from_db()
        assert directive.state == Directive.State.INTERPRETED
        assert directive.sketch is not None
        assert directive.sketch.kind == "activation_only"

        # Stage 4 — their always answer admits the interpreted design with no second question.
        assert directive.sketch.setting_key == SETTING_KEY
        assert tick().action == "admitted"
        assert DeferredQuestion.objects.filter(options_hash__startswith="directive_ratify:").count() == 1

        # Stage 5 — activation_only skips IMPLEMENTING; the admission baseline is snapshotted for real.
        assert tick().action == "configuring"
        directive.refresh_from_db()
        baseline = directive.baseline_snapshot
        assert baseline is not None
        assert baseline.overlay == SCOPE
        assert baseline.recipe_sha  # provenance stamped
        assert FactoryScoreSnapshot.objects.filter(overlay=SCOPE).exists()

        # Stage 6 — byte-conformance writes the ConfigSetting row; it reads back through the resolver.
        assert tick().action == "verifying"
        assert get_effective_settings(SCOPE).review_auto_daily_cap == 1

        # Stage 7 — the user-visible outcome: the loop-applied activation arms the review cap's tooth.
        held = Ticket.objects.create(
            overlay=SCOPE,
            issue_url="https://gitlab.example/acme/repo-a/-/merge_requests/1",
            role=Ticket.Role.REVIEWER,
            extra={ORIGIN_KEY: AUTOMATIC, SLOT_DAY_KEY: _owner_today().isoformat()},
        )
        Task.objects.create(ticket=held, session=Session.objects.create(ticket=held), phase="reviewing")
        waiting = Ticket.objects.create(
            overlay=SCOPE, issue_url="https://gitlab.example/acme/repo-a/-/merge_requests/2", role=Ticket.Role.REVIEWER
        )
        assert daily_slot_open(waiting) is False
        assert daily_slot_open(held) is True

        # Stage 8 — past the horizon, all five evidence classes read by the REAL readers → FULFILLED.
        directive.refresh_from_db()
        assert directive.verify_started_at is not None
        past_horizon = directive.verify_started_at + timedelta(days=8)
        assert tick(now=past_horizon).action == "fulfilled"
        directive.refresh_from_db()
        assert directive.state == Directive.State.FULFILLED
        assert directive.decision_reason == "all five evidence classes green"


class TestProofCaseTimeoutBound:
    """The nested-pytest proof case carries its own bound, not the global 60s."""

    def _global_timeout(self) -> int:
        pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
        return int(tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]["timeout"])

    def test_proof_case_bound_exceeds_the_global_default(self) -> None:
        assert self._global_timeout() < PROOF_CASE_TIMEOUT_SECONDS

    def test_proof_case_carries_the_explicit_timeout_marker(self) -> None:
        marks = getattr(TestProofCaseFulfilled.test_captured_to_fulfilled_end_to_end, "pytestmark", [])
        timeouts = [mark.args[0] for mark in marks if mark.name == "timeout"]
        assert timeouts == [PROOF_CASE_TIMEOUT_SECONDS]
