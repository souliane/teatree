"""Record every shell-denied hand-back that carries a maker≠checker write, short-circuiting on the first error."""

from collections.abc import Callable

from teatree.agents.agent_verdict_sites import AgentVerdicts
from teatree.agents.fix_record_recorder import record_returned_fix_record
from teatree.agents.news_scan_recorder import record_returned_news_scan
from teatree.agents.result_schema import AgentResultBlob
from teatree.agents.review_context_recorder import record_returned_review_context
from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.agents.review_publication import ReviewPublication
from teatree.agents.runner_result import ResultEnvelopeError
from teatree.agents.ticket_sweep_recorder import verify_returned_ticket_sweep
from teatree.core.gates.critic_gate import record_returned_critic_verdict
from teatree.core.gates.directive_interpret_gate import record_returned_directive_interpretation
from teatree.core.models import Task


def record_returned_envelopes(
    task: Task,
    result: AgentResultBlob,
    *,
    phase: str,
    envelope_parsed: bool | ResultEnvelopeError,
    schedule_review: Callable[[ReviewPublication], None] | None = None,
) -> str:
    """Record each typed verdict/sketch a shell-denied headless phase RETURNS instead of writing.

    The orchestrator (a different actor) records it here. Each recorder is a no-op unless its own
    dispatch/verdict is present on the task, and returns an error string when the returned artifact is
    malformed or maker-graded — the first such error stops the chain so the caller fails the task.

    Unparsed prose owes no review context: a prose-only verdict review is bound to its head
    by :func:`record_unrecorded_review_outcome` instead, and the context recorder would reject
    the same run for carrying no parseable envelope.
    """
    context_error = "" if envelope_parsed is False else record_returned_review_context(task, result, phase=phase)
    if context_error:
        return context_error
    review_error = record_returned_review_envelope(task, result, phase=phase, schedule_publication=schedule_review)
    if review_error:
        return review_error
    critic_error = record_returned_critic_verdict(task, result)
    if critic_error:
        return critic_error
    AgentVerdicts.critic_items(task, result)
    fix_error = record_returned_fix_record(task, result)
    sweep_error = fix_error or verify_returned_ticket_sweep(result, task=task)
    return (
        sweep_error
        or record_returned_directive_interpretation(task, result)
        or record_returned_news_scan(task, result, phase=phase)
    )
