"""A refused owner stop never discards the finished work behind it.

When the stop is refused but the result is recordable, the recorder completes the task without the stop and
parks the refused question as an internal row, withheld for the gate's reasons, never posted as written.

A shipping run's work is the opened pull request. Until one is open its stop is all it has to say, so a refused stop
is sent back to be asked again and the ticket stays where it is.
"""

from teatree.agents.envelope_refusal import is_owner_stop_refusal
from teatree.agents.result_schema import AgentResultBlob, ProseSummaryPolicy, required_evidence_for_phase
from teatree.agents.result_schema_owner_stop import owner_stop_refusal_reason
from teatree.core.modelkit.phases import ANSWERING_PHASES, normalize_phase
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.core.models.question_text import needs_input_marker
from teatree.core.models.question_withheld import WITHHELD_ACTION
from teatree.core.models.task_phase_disposition import phase_output_reached
from teatree.core.question_heal import record_withheld

_OWNER_STOP_KEYS = frozenset(
    {"needs_user_input", "user_input_reason", "user_input_kind", "user_input_checked", "user_input_card"}
)
_DEFAULT_QUESTION = "Agent needs human input"
_SHIPPING = "shipping"


def salvageable_refusal(error: str, result: AgentResultBlob, phase: str, *, ticket_id: int) -> bool:
    """Whether the phase has a deliverable to re-check without its refused stop.

    The recorder alone checks that deliverable; summaries and answers remain phase-specific.
    """
    if not is_owner_stop_refusal(error):
        return False
    if normalize_phase(phase) == _SHIPPING:
        # Read now: the pull request opened, and moved the ticket, while the run was at work.
        return phase_output_reached(Ticket.objects.get(pk=ticket_id), _SHIPPING)
    return (
        bool(result.get("files_modified"))
        or normalize_phase(phase) in ANSWERING_PHASES
        or bool(required_evidence_for_phase(phase))
        or (ProseSummaryPolicy.accepted(phase) and bool(result.get("summary")))
        or any(value for key, value in without_owner_stop(result).items() if key not in {"summary", "answer"})
    )


def without_owner_stop(result: AgentResultBlob) -> AgentResultBlob:
    return {key: value for key, value in result.items() if key not in _OWNER_STOP_KEYS}


def withhold_refused_stop(task: Task, stop: AgentResultBlob, refusal: str) -> DeferredQuestion:
    question = str(stop.get("user_input_reason") or "").strip() or _DEFAULT_QUESTION
    return record_withheld(
        question,
        [owner_stop_refusal_reason(refusal)],
        parked_task=task,
        task_session=task.session,
        dedupe_marker=needs_input_marker(task.ticket_id, question),
    )


def withheld_stop_lines(task: Task) -> list[str]:
    """The line a phase queued behind a withheld stop starts with: what was withheld, why, and the way to re-ask."""
    if task.parent_task_id is None:
        return []
    rows = DeferredQuestion.internal_pending().filter(
        parked_task_id=task.parent_task_id, audits__action=WITHHELD_ACTION
    )
    return [
        f"Your earlier stop for the owner was withheld ({note}): {row.question} "
        "If only the owner can decide it, ask it again in plain words with `t3 <overlay> questions record`; "
        "otherwise decide it yourself."
        for row in rows
        for note in row.audits.filter(action=WITHHELD_ACTION).values_list("note", flat=True)[:1]
    ]
