"""Shared fixtures for the directive dogfood — the proof-case + real-component seams.

The proof-case is the sentence "max 1 automatic colleague review per day". Its
interpreter answer is the review admission's daily cap, which already exists —
so the sketch is ``activation_only`` (configure, don't build). :data:`EXEMPLAR_ENVELOPE`
is that answer once, doing three jobs: the dogfood's recorded interpretation, the
metered eval's expected answer, and the exemplar the interpret doctrine already cites.
"""

import datetime as dt
from collections.abc import Callable

from django.core.management import call_command

from teatree.core.factory.factory_signal_queries import SignalReading, SignalStatus
from teatree.core.factory.factory_signals import Direction, FactorySignalsReport, SignalRow, SignalVerdict
from teatree.core.gates.directive_interpret_gate import record_returned_directive_interpretation
from teatree.core.models import DirectiveDispatch
from teatree.core.models.directive import Directive
from teatree.loop.self_improve.budget import BudgetVerdict
from teatree.loops.directive_loop.tick import DirectiveTickResult, TickSeams, run_tick
from teatree.loops.directive_loop.verify import VerifySeams
from teatree.loops.shared.guards import GuardSeams
from tests._owner_channel import answer_on_slack

#: The canonical directive sentence. The customer overlay it would ship for is carried
#: by :data:`SCOPE`, never baked into the public repo as a brand string.
PROOF_CASE_TEXT = "Max 1 automatic colleague review per day."

#: The always-registered dogfood overlay — the only one guaranteed present in CI, so
#: the recorder's ``validate_activation_scope`` resolves it.
SCOPE = "t3-teatree"

#: The setting the proof-case constraint reduces to.
SETTING_KEY = "review_auto_daily_cap"

#: A DB-free, pure-logic node the sketch's acceptance re-run exercises for real via
#: ONE ``run_acceptance_tests`` subprocess (evidence class 2). Chosen DB-free so the
#: nested pytest never provisions a database or touches any real store.
ACCEPTANCE_NODE_ID = (
    "tests/teatree_loops/directive_loop/test_verify.py::TestHorizonElapsed::test_elapsed_after_the_horizon"
)

#: The checked-in expected interpretation for the proof-case — one artifact, three
#: jobs (dogfood input, metered-eval expected answer, cited few-shot exemplar).
#: ``kind="activation_only"`` because duplication-first found the review cap's mechanism already
#: expresses the constraint; the sketch names the real setting, the real core seam,
#: and records the N=2-litmus rejected alternative.
EXEMPLAR_ENVELOPE: dict = {
    "directive_interpretation": {
        "interpreter_identity": "dogfood-fixture",
        "constraint_statement": "At most 1 automatic colleague review per day.",
        "sketch": {
            "kind": "activation_only",
            "setting_key": SETTING_KEY,
            "setting_type": "int",
            "neutral_default": 10,
            "policy_chokepoint": "src/teatree/core/models/ticket_review_admission.py::daily_slot_open",
            "activation_scope": SCOPE,
            "activation_value": 1,
            "rejected_alternatives": [
                "overlay-local review hook — fails N=2: a second overlay wanting max 2 would need code",
            ],
            "acceptance_tests": [ACCEPTANCE_NODE_ID],
            "refactors": [],
            "behavior_probe": "review_cap_violations",
            "probe_none_reason": "",
        },
    },
}


def _healthy_report() -> FactorySignalsReport:
    """A trusted signals report (no instrumentation gap) so G3 passes for real inputs."""
    row = SignalRow(
        provider_id="review_catch",
        kind="quant",
        reading=SignalReading(value=0.9, sample_size=50, window_days=28, status=SignalStatus.OK),
        direction=Direction.HIGHER_IS_BETTER,
        red_when=None,
        baseline_value=0.9,
        delta=0.0,
        tripped=False,
        verdict=SignalVerdict.OK,
    )
    return FactorySignalsReport(
        window_days=28, generated_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC), signals=[row], verdict=SignalVerdict.OK
    )


def dogfood_guard_seams() -> GuardSeams:
    """The two justified guard seams: G3 (healthy signals) + G4 (budget allow).

    G1/G1b and G2 resolve from the real ``ConfigSetting`` rows; only the
    host-wide G3/G4 stay injected.
    """
    return GuardSeams(signal_report=_healthy_report(), budget=BudgetVerdict.allow())


def tick(
    *,
    now: dt.datetime | None = None,
    verify_seams: VerifySeams | None = None,
    merged_probe: Callable[[Directive], bool] | None = None,
) -> DirectiveTickResult:
    """Advance the oldest active directive ONE step through the real pipeline."""
    seams = TickSeams(guards=dogfood_guard_seams(), verify_seams=verify_seams, merged_probe=merged_probe)
    return run_tick(overlay=SCOPE, now=now, seams=seams)


def drive_activation_only_to_verifying() -> Directive:
    """Drive the proof-case ``activation_only`` directive CAPTURED → VERIFYING for real.

    The terse path Tests B/C share for the pre-violation setup: real CLI capture and their
    always answer, real interpret dispatch, real recorder, real activation write. The
    per-stage assertions are Test A's job — this only reaches the horizon.
    """
    call_command("directive", "capture", PROOF_CASE_TEXT, scope=SCOPE)
    directive = Directive.objects.get()
    answer_on_slack(directive.ratify_question, "Always, for new work")
    tick()  # CAPTURED → interpret_dispatched
    task = DirectiveDispatch.objects.get(directive=directive).task
    record_returned_directive_interpretation(task, EXEMPLAR_ENVELOPE)  # → INTERPRETED
    tick()  # INTERPRETED → admitted
    tick()  # ADMITTED → configuring
    tick()  # CONFIGURING → verifying
    directive.refresh_from_db()
    return directive
