"""The one sentence an admin's thread gets about a message the factory handed to a running task, in plain words."""

_OUTCOMES = {
    "accepted_current_turn": "the running task took it in its current turn",
    "accepted_new_turn": "the running task took it as a new turn",
    "accepted_next_turn": "the running task takes it as its next turn, once its current one ends",
    "accepted_inbox_read": "the running task read it from its inbox",
    "queued_resume": "it waits for the same task, which reads it when it resumes",
    "answered_resume": "the task was asked to resume from this answer",
    "queued": "it waits for the task's next run",
    "rejected": "the running task did not take it",
    "unknown_delivery": "it was sent, but the factory could not confirm the task received it",
    "unknown_session": "no running session was found for it",
    "unknown_task": "no task was found for it",
    "duplicate_mismatch": "a different message already used its message id, so it was not passed on",
}


def receipt_sentence(outcome: str) -> str:
    return f"Your message: {_OUTCOMES.get(outcome, outcome.replace('_', ' '))}."


def session_state(state: str, tool_calls: object) -> str:
    return f"Your message: the task is {state.replace('_', ' ')}, after {tool_calls} tool calls."


def task_status_line(phase: str, status: str) -> str:
    return f"A {phase.replace('_', ' ')} task, {status.replace('_', ' ')}"
