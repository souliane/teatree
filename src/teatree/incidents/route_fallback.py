"""Per-task exclusion for route candidates that failed the work itself, and the sweep's verdict once none is left."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from teatree.agents.envelope_refusal import (
    is_review_shape_refusal,
    is_rubric_grades_refusal,
    is_unparseable_envelope_refusal,
)
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import SkillRouteSelection, overlay_phase_candidates, task_overlay
from teatree.agents.harness_registry import UnknownHarnessError
from teatree.config import get_effective_settings
from teatree.config.agent_spawn import AgentRouteCandidate, resolve_agent_config
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import (
    VENUE_LIMIT_PREFIX,
    WRONG_HEAD_RETRY_PREFIX,
    FailureKind,
    classify_failure,
    is_comment_check_refusal,
)
from teatree.core.models import Task, TaskAttempt
from teatree.incidents.owner_stop_refusal import quotes_owner_stop_shape
from teatree.loop.transient_requeue_halt import spent_retries_halt

ROUTE_WORK_FAILURES = frozenset(
    {
        FailureKind.LANDING_UNVERIFIED,
        FailureKind.NO_RESULT_ENVELOPE,
        FailureKind.EVIDENCE_MISSING,
        FailureKind.RECORDING_REFUSED,
        FailureKind.RESULT_SCHEMA_INVALID,
        FailureKind.RESULT_ERROR,
        FailureKind.CONTEXT_EXHAUSTED,
        FailureKind.HARNESS_CRASH,
        FailureKind.HARNESS_CONTROL_TIMEOUT,
        FailureKind.AGENT_ABANDONED,
        # Refused before it opened (no grant, no executable, a held login): the same candidate refuses again.
        FailureKind.HARNESS_REFUSED,
    }
)


@dataclass(frozen=True)
class RouteSweep:
    reopen: bool
    reason: str = ""


class RouteSelector(Protocol):
    def __call__(
        self, context: HarnessBuildContext, *, skills: list[str], phase_candidates: list[str]
    ) -> SkillRouteSelection | None: ...


def _is_review_envelope_refusal(attempt: TaskAttempt) -> bool:
    """A reviewer's envelope refused before any verdict is recorded; the same reviewer fixes it by re-emitting it."""
    error = attempt.error
    return normalize_phase(attempt.task.phase) in ENVELOPE_VERDICT_PHASES and (
        is_review_shape_refusal(error)
        or is_comment_check_refusal(error)
        or is_rubric_grades_refusal(error)
        or is_unparseable_envelope_refusal(error)
        or error.startswith(WRONG_HEAD_RETRY_PREFIX)
    )


def _is_venue_limit(attempt: TaskAttempt) -> bool:
    """The candidate answered that it cannot carry this review at all, which no later attempt on it changes."""
    return (
        attempt.route_candidate_index is not None
        and attempt.outcome in TaskAttempt.FAILED_OUTCOMES
        and attempt.error.startswith(VENUE_LIMIT_PREFIX)
    )


def _is_route_work_failure(attempt: TaskAttempt) -> bool:
    # Re-derived as well: a kill recorded before its kind existed is stored as a harness crash.
    return (
        attempt.route_candidate_index is not None
        and attempt.outcome in TaskAttempt.FAILED_OUTCOMES
        and attempt.failure_kind in ROUTE_WORK_FAILURES
        and not quotes_owner_stop_shape(attempt.error)
        and not _is_review_envelope_refusal(attempt)
        and not _is_venue_limit(attempt)
        and classify_failure(attempt.error) != FailureKind.INTERRUPTED
    )


def _router_picks_an_untried_candidate(
    task: Task, attempt: TaskAttempt, tried: set[tuple[str, str]], select_route: RouteSelector
) -> bool:
    overlay = task_overlay(task)
    context = HarnessBuildContext(
        task=task, phase=task.phase or None, settings=get_effective_settings(overlay), overlay=overlay or ""
    )
    try:
        pick = select_route(
            context,
            skills=list(dict.fromkeys([*attempt.skills_loaded, attempt.route_source_skill])),
            phase_candidates=overlay_phase_candidates(task, task.phase),
        )
    except (UnknownHarnessError, ValueError):
        return False
    return pick is not None and (pick.candidate.harness, pick.candidate.model) not in tried


def route_sweep(task: Task, attempt: TaskAttempt | None, select_route: RouteSelector) -> RouteSweep | None:
    """What the recovery sweep does with a FAILED *task* whose newest *attempt* ran on a fallback chain.

    The sweep reopens past the retry budget only for a candidate *select_route*, the router's own
    selection, would run on the next dispatch. A candidate that answered a review venue limit is out of
    the route for this task: the venue limit reopens the task on whichever candidate is left, and the sweep
    halts once none is left or each one that is left has failed. ``None`` leaves the task to the ordinary retry:
    not a route failure (a refused review envelope is corrected on its own candidate), a single-candidate
    route, a failure the attempt did not record (a third party failed the task), a kind that has spent the
    retries its recovery row allows (the ordinary sweep halts it), or no candidate left that the router
    would run for the first time.
    """
    if (
        attempt is None
        or task.failure_reason.strip() != attempt.error.strip()
        or not (_is_route_work_failure(attempt) or _is_venue_limit(attempt))
    ):
        return None
    route = resolve_agent_config().route(attempt.route_source_skill)
    if not route[1:]:
        return None
    candidates = [(candidate.harness, candidate.model) for candidate in route]
    if (attempt.selected_harness, attempt.selected_model) not in candidates:
        return None
    past = sorted(task.attempts.all(), key=lambda past: past.pk)
    failed = {(a.selected_harness, a.selected_model): a for a in past if _is_route_work_failure(a)}
    unfit = {(a.selected_harness, a.selected_model): a for a in past if _is_venue_limit(a)}
    fit = [candidate for candidate in candidates if candidate not in unfit]
    venue_limited = _is_venue_limit(attempt)
    if not fit or (not venue_limited and set(fit) <= failed.keys()):
        return RouteSweep(reopen=False, reason=_exhausted_reason(candidates, failed, unfit))
    tried = set(unfit) if venue_limited else set(failed) | set(unfit)
    retries_left = spent_retries_halt(task, classify_failure(attempt.error)) is None
    if retries_left and _router_picks_an_untried_candidate(task, attempt, tried, select_route):
        return RouteSweep(reopen=True)
    return None


def _exhausted_reason(
    candidates: Sequence[tuple[str, str]],
    failed: dict[tuple[str, str], TaskAttempt],
    unfit: dict[tuple[str, str], TaskAttempt],
) -> str:
    named = [
        f"{harness} {model} (attempt {unfit[harness, model].pk}, cannot review here)"
        if (harness, model) in unfit
        else f"{harness} {model} (attempt {failed[harness, model].pk})"
        for harness, model in candidates
    ]
    return "every route candidate failed this task: " + "; ".join(named)


def failed_route_candidates(task: Task, candidates: Sequence[AgentRouteCandidate]) -> dict[int, int]:
    """Candidate index -> the newest attempt that failed this task's work on that harness and model."""
    failed = {
        (attempt.selected_harness, attempt.selected_model): attempt.pk
        for attempt in task.attempts.order_by("pk")
        if _is_route_work_failure(attempt)
    }
    return {
        index: failed[key]
        for index, candidate in enumerate(candidates)
        if (key := (candidate.harness, candidate.model)) in failed
    }
