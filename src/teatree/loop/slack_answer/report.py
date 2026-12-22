from dataclasses import dataclass


@dataclass(slots=True)
class SlackAnswerReport:
    """One cycle's outcome — for the mgmt command's ``--json`` report.

    ``dispatched`` and ``covered`` are the orchestration halves and are
    deliberately separate: they answer "how much work did this cycle create"
    versus "how much did it decline to duplicate", and collapsing them would
    hide a dedupe that stopped working.
    """

    processed: int = 0
    eyes_reacted: int = 0
    acked: int = 0
    answered_simple: int = 0
    dispatched: int = 0
    covered: int = 0
    answered_question: int = 0
    steered: int = 0
    already_delivered: int = 0
    stopped: int = 0
    held: int = 0
    withheld: int = 0
    unavailable: int = 0
    inspected: int = 0
    errors: int = 0
    skipped_no_backend: int = 0
