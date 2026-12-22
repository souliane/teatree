from unittest.mock import patch

from django.test import TestCase

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.modelkit.phases import EVALS_PHASE
from teatree.core.models import KnownIssue, Task
from teatree.loop.scanners.base import ScanSignal
from teatree.loops.evals.loop import MINI_LOOP
from teatree.token_report import EvalReserveDecision

OVERLAY = "t3-teatree"


def _fire(reserve: EvalReserveDecision, *, paid_route_open: bool = False) -> list[ScanSignal]:
    with (
        patch("teatree.loop.global_scanner_factories._active_overlay_anchor", return_value=OVERLAY),
        patch("teatree.agents.credential_policy.metered_route_allowed", return_value=paid_route_open),
    ):
        (job,) = MINI_LOOP.build_jobs()
        job.scanner.reserve_met = lambda: reserve
        return job.scanner.scan()


class TestEvalsLoopFire(TestCase):
    def test_a_due_fire_queues_one_deterministic_evals_task_on_the_eval_anchor(self) -> None:
        signals = _fire(EvalReserveDecision(met=True))

        assert [signal.kind for signal in signals] == ["evals.queued"]
        task = Task.objects.get(phase=EVALS_PHASE)
        assert task.ticket.issue_url == LoopAnchorScheme.EVAL_LOCAL.url(OVERLAY)

    def test_a_second_fire_while_the_task_waits_queues_nothing_more(self) -> None:
        _fire(EvalReserveDecision(met=True))
        signals = _fire(EvalReserveDecision(met=True))

        assert [signal.kind for signal in signals] == ["evals.not_due"]
        assert Task.objects.filter(phase=EVALS_PHASE).count() == 1

    def test_exhausted_plans_fall_back_to_the_api_keys_when_the_paid_order_is_open(self) -> None:
        signals = _fire(EvalReserveDecision(met=False, reason="all exhausted"), paid_route_open=True)

        assert [signal.kind for signal in signals] == ["evals.queued"]
        assert Task.objects.filter(phase=EVALS_PHASE).count() == 1

    def test_no_capacity_grades_nothing_and_retries_with_the_reason_in_health(self) -> None:
        signals = _fire(EvalReserveDecision(met=False, reason="all configured OAuth accounts are exhausted"))

        assert [signal.kind for signal in signals] == ["evals.held"]
        assert signals[0].payload["retry"] is True
        assert not Task.objects.filter(phase=EVALS_PHASE).exists()
        assert KnownIssue.objects.open().filter(fingerprint=f"cadence-held:{EVALS_PHASE}:{OVERLAY}").exists()

    def test_the_loop_declares_its_phase_and_that_it_spends_model_calls(self) -> None:
        assert MINI_LOOP.periodic_phases == (EVALS_PHASE,)
        assert MINI_LOOP.determinism.value == "ai"
