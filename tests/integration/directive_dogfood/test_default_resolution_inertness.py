"""Test D — what a fresh install actually does at DEFAULT resolution.

An earlier change made directive intake active, so the tick is no longer a
TOTAL no-op: at default resolution the INTAKE arc runs and a captured directive IS
interpreted. What keeps a fresh install inert is now structural rather than a flag —
the seeded ``Loop`` row forges no manual override (so what ticks is the preset's
decision, never a value the seed wrote), the ``DIRECTIVE`` router DROPs (so nothing is
captured unprompted), and the owner's always-or-once answer stops the arc before anything is done.

These pin exactly that, honestly: intake advances, and the EFFECTFUL counts stay zero.
Delta vs ``tests/teatree_loops/directive_loop/test_tick.py`` (which passes a
``SimpleNamespace``): this pins the RESOLVER-LEVEL default, on real components, from a
pristine test DB.
"""

from django.test import TestCase

from teatree.core.asking.standing_question import capture_and_ask
from teatree.core.intake.event_router import RoutedAction, route_event
from teatree.core.models import ConfigSetting, DirectiveDispatch, IncomingEvent, IntentClassification, Loop
from teatree.core.models.directive import Directive
from teatree.loop.self_improve.budget import BudgetVerdict
from teatree.loops.directive_loop.guards import evaluate_execution_guards
from teatree.loops.directive_loop.loop import DIRECTIVE_LOOP_NAME
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.loops.shared.guards import GuardSeams
from tests._owner_channel import answer_on_slack
from tests.integration.directive_dogfood.exemplar import PROOF_CASE_TEXT, SCOPE, tick


class TestDefaultResolutionInertness(TestCase):
    def test_default_resolution_interprets_but_writes_no_config(self) -> None:
        directive = capture_and_ask(PROOF_CASE_TEXT, source=Directive.Source.CLI, scope=SCOPE)

        assert tick().action == "pending"  # settings=None → the REAL default resolution (no enablement rows)
        assert DirectiveDispatch.objects.count() == 0

        # Their always answer lets the intake arc dispatch the interpreter and stop. Nothing
        # EFFECTFUL happens — no config write, no score snapshot — and the directive stays CAPTURED.
        answer_on_slack(directive.ratify_question, "Always, for new work")
        result = tick()
        assert result.action == "interpret_dispatched"
        assert DirectiveDispatch.objects.count() == 1
        assert ConfigSetting.objects.count() == 0
        assert Directive.objects.get(pk=directive.pk).state == Directive.State.CAPTURED

    def test_the_execution_arc_passes_with_live_critic_and_adequate_budget(self) -> None:
        assert evaluate_execution_guards(seams=GuardSeams(budget=BudgetVerdict.allow())).ok

    def test_the_seeded_loop_row_forges_no_manual_override(self) -> None:
        # What keeps the row from ticking is the preset's opinion, not a value the seed
        # writes into the manual-override slot — which would outrank every preset.
        seed_default_loops_and_prompts()
        assert Loop.objects.get(name=DIRECTIVE_LOOP_NAME).enabled is None

    def test_directive_intent_drops_at_default_routing(self) -> None:
        # Ambient directive detection is deleted — a DIRECTIVE-classified event is
        # unrouteable and DROPs; the only Directive producer is the explicit capture CLI.
        event = IncomingEvent(source=IncomingEvent.Source.SLACK, channel_ref="C1", body=PROOF_CASE_TEXT)
        classification = IntentClassification(event=event, intent=IntentClassification.Intent.DIRECTIVE)

        assert route_event(event, classification).kind == RoutedAction.Kind.DROP
