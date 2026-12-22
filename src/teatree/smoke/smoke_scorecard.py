"""Score a smoke run once its rubric and its ticket card are both final, store the score and say it on the ticket.

The follow-up stores what the rubric said (:func:`outcome_of`); the ticket card supplies cost, hours and the moves.
The score itself is :func:`teatree.smoke.smoke_score.score_run`; this module only gathers the facts and writes.
"""

import logging
from typing import Any

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.issue_hygiene import write_issue_comment
from teatree.core.models import Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.base import ScanSignal
from teatree.ops.models.smoke_run_score import SmokeRunScore
from teatree.scorecard.constants import TICKET_KEY
from teatree.smoke import smoke_rubric
from teatree.smoke.smoke_score import SUB_SCORES, Recipe, RunFacts, score_run
from teatree.smoke.worker_probes import SMOKE_RUN_KEY

logger = logging.getLogger(__name__)

OUTCOME_KEY = "smoke_outcome"
SCORE_KEY = "smoke_score"
SCORE_MARKER = "factory-smoke-score:"


def outcome_of(rubric: smoke_rubric.Rubric) -> dict[str, Any]:
    """What the final rubric of a run says, in the shape stored on its ticket until the card is ready."""
    results = {entry.id: entry.result for entry in rubric.entries}
    return {
        "instance": rubric.header.instance,
        "image": rubric.header.image,
        "totals": rubric.totals,
        "merged": results.get("merge") == smoke_rubric.WORKED,
        "issue_closed": results.get("issue-closed") == smoke_rubric.WORKED,
    }


def facts_of(ticket: Ticket) -> RunFacts:
    outcome, card = ticket.extra[OUTCOME_KEY], ticket.extra[TICKET_KEY]
    totals = outcome["totals"]
    return RunFacts(
        worked=totals[smoke_rubric.WORKED],
        failed=totals[smoke_rubric.FAILED],
        blocked=totals[smoke_rubric.BLOCKED],
        not_testable=totals[smoke_rubric.NOT_TESTABLE],
        cost_usd=float(card["cost_usd"]),
        elapsed_hours=float(card["elapsed_hours"]),
        failed_tasks=int(card["failed"]),
        backward=int(card["backward"]),
        repeated=int(card["repeated"]),
        stranded=len(card["stranded"]),
        human_touches=len(card["human_touches"]),
        mr_opened=ticket.pull_requests.exists(),
        merged=bool(outcome["merged"]),
        issue_closed=bool(outcome["issue_closed"]),
        cost_estimated_share=float(card.get("cost_estimated_share", 0.0)),
        tokens=int(card.get("tokens", 0)),
    )


def _delta(row: SmokeRunScore, other: int | None, against: str) -> str:
    return f"{row.score - other:+d} against the {against}" if other is not None else f"no {against} yet"


def comment_text(row: SmokeRunScore, recipe: Recipe) -> str:
    earlier = list(SmokeRunScore.objects.before(row.run, row.instance).values_list("score", flat=True))
    counted = earlier[: recipe.baseline_runs]
    parts = ", ".join(f"{name} {getattr(row, name):.0%}" for name in SUB_SCORES)
    lines = [
        f"{SCORE_MARKER} {row.run}",
        "",
        f"Smoke score: {row.score} of 100 ({row.verdict}). {parts}.",
        f"Started {row.started}: compared only with the runs of {row.instance} started the same way.",
        f"{row.coverage:.0%} of the checks could be tested; the rest are not testable yet and are not scored.",
        (
            f"Cost {row.cost_usd:.2f} USD ({row.estimated_share:.0%} of it estimated from list prices), "
            f"{row.hours:.1f} h, {row.tokens} tokens."
        ),
        (
            f"{_delta(row, earlier[0] if earlier else None, 'previous run')}; "
            f"{_delta(row, max(counted, default=None), f'best of the last {recipe.baseline_runs} runs')}."
        ),
    ]
    if row.no_baseline:
        lines.append("There is no earlier run to compare cost and hours with, so efficiency counts as full.")
    if row.over_cost_ceiling:
        lines.append(f"The cost is above the ceiling of {recipe.cost_ceiling_usd:.2f} USD.")
    return "\n".join(lines)


def score_runs(host: CodeHostBackend, overlay_name: str) -> list[ScanSignal]:
    """Score each run whose rubric outcome and ticket card are both stored, once."""
    waiting = (
        Ticket.objects.filter(overlay=overlay_name, extra__has_key=OUTCOME_KEY)
        .filter(extra__has_key=TICKET_KEY)
        .exclude(extra__has_key=SCORE_KEY)
    )
    recipe = Recipe.of(get_overlay(overlay_name).config)
    signals: list[ScanSignal] = []
    for ticket in waiting:
        run, outcome = ticket.extra[SMOKE_RUN_KEY], ticket.extra[OUTCOME_KEY]
        facts = facts_of(ticket)
        instance = str(outcome["instance"])
        row = SmokeRunScore.objects.record(
            run=run,
            instance=instance,
            image=str(outcome["image"]),
            facts=facts,
            scored=score_run(facts, SmokeRunScore.objects.baseline(run, instance, recipe), recipe),
        )
        try:
            write_issue_comment(
                host=host, issue_url=ticket.issue_url, body=comment_text(row, recipe), action="smoke_score"
            )
        except Exception:  # the row is kept and the next tick posts the comment again
            logger.warning("smoke: the score of %s could not be posted on its ticket", run, exc_info=True)
            continue
        ticket.merge_extra(set_keys={SCORE_KEY: row.score})
        signals.append(ScanSignal("smoke_score", f"smoke run {run} scored {row.score} ({row.verdict})", {"run": run}))
    return signals
