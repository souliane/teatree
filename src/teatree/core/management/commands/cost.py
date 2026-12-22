"""``t3 cost`` — SDK-equivalent spend of the loop's detached headless Agent-SDK usage.

From 2026-06-15 the Agent SDK bills headless usage against a monthly credit at
standard API rates. This command totals the cost captured on each
:class:`~teatree.core.models.task_attempt.TaskAttempt` for the current billing
cycle, broken down per model, with a linear end-of-cycle projection.

Also reports GitHub's agentic-workflow ET (effective tokens) metric
and splits both dollars and ET by Layer-2 lane
(subscription, metered, or managed) so routing across
providers remains observable.

The lane split only covers HEADLESS attempts, matching this command's
existing scope. Under the default ambient-credential dispatch (no explicit
``agent_harness_provider`` pin) a run's lane is unattributed (``""``),
bucketed under the ``unattributed`` lane in ``per_lane_*``
(:data:`~teatree.core.cost.UNATTRIBUTED_LANE`); ``subscription`` only
appears here for a run explicitly pinned to ``subscription_oauth``.

Read-only: every query underneath is a select. The billing cycle is the calendar
month.
The report is routed through the machine-output seam — JSON on stdout under
``--json``, the human view on stderr — and returned as the typed payload.
"""

from typing import IO, Annotated, TypedDict, cast

import typer
from django.utils import timezone

from teatree.core.machine_output import MachineOutputCommand, emit


class CostPayload(TypedDict):
    """The wire shape of ``t3 cost --json``."""

    chip: str
    cycle_start: str
    cycle_to_date_usd: float
    projected_month_end_usd: float
    attempts: int
    per_model_usd: dict[str, float]
    effective_tokens_total: float
    per_lane_usd: dict[str, float]
    per_lane_effective_tokens: dict[str, float]
    estimated_usd: float
    per_lane_cache_hit_ratio: dict[str, float]
    per_phase_cache_hit_ratio: dict[str, float]


class Command(MachineOutputCommand):
    # TyperCommand doesn't override BaseCommand.handle; the typed return is MachineOutputCommand's contract.
    def handle(  # ty: ignore[invalid-method-override]
        self,
        *,
        json_output: Annotated[
            bool,
            typer.Option("--json", help="Emit the structured report as JSON instead of the human view."),
        ] = False,
    ) -> CostPayload:
        """Print cycle-to-date SDK-equivalent spend."""
        from teatree.core.cost import CostReport, cycle_start, cycle_start_datetime
        from teatree.core.models.task_attempt import TaskAttempt

        today = timezone.localdate()
        start_dt = cycle_start_datetime(today)

        breakdown = TaskAttempt.objects.filter(started_at__gte=start_dt).cost_breakdown()
        report = CostReport.build(
            breakdown,
            cycle_start_date=cycle_start(today),
            today=today,
        )

        payload: CostPayload = {
            "chip": report.chip(),
            "cycle_start": report.cycle_start_date.isoformat(),
            "cycle_to_date_usd": round(breakdown.total_usd, 4),
            "projected_month_end_usd": round(report.projected_month_end_usd, 4),
            "attempts": breakdown.attempts,
            "per_model_usd": {tier: round(amount, 4) for tier, amount in breakdown.per_tier_usd.items()},
            "effective_tokens_total": round(breakdown.effective_tokens_total, 2),
            "per_lane_usd": {lane: round(amount, 4) for lane, amount in breakdown.per_lane_usd.items()},
            "per_lane_effective_tokens": {
                lane: round(amount, 2) for lane, amount in breakdown.per_lane_effective_tokens.items()
            },
            "estimated_usd": round(breakdown.estimated_usd, 4),
            "per_lane_cache_hit_ratio": {
                lane: round(ratio, 4) for lane, ratio in breakdown.per_lane_cache_hit_ratio.items()
            },
            "per_phase_cache_hit_ratio": {
                phase: round(ratio, 4) for phase, ratio in breakdown.per_phase_cache_hit_ratio.items()
            },
        }
        self.print_result = False
        emit(
            payload,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human="\n".join(report.render_lines()),
        )
        return payload
