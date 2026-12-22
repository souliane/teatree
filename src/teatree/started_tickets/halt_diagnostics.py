"""What a halted step's card and briefs quote: the stall's route, the halt reason and the last attempt's error."""

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.models import TaskAttempt
from teatree.core.models.stall_escalation import stall_facts
from teatree.core.repair_loop import RepairHalt
from teatree.started_tickets import investigation, phases
from teatree.started_tickets.verdict import Anchor, Verdict

_ERROR_EXCERPT = 1500


def original_stall(verdict: Verdict, anchor: Anchor | None, investigated: investigation.Outcome | None) -> str:
    facts = verdict.stall
    if facts is None:
        attempts = phases.phase_attempts(verdict.ticket, verdict.phase, since=anchor.at if anchor else None)
        if not attempts:
            return ""
        facts = stall_facts(attempts)
    if investigated is investigation.Outcome.UNDECIDED:
        return f"Original {verdict.phase} step: {facts.sentences()}"
    return facts.route.sentence


def halt_excerpt(verdict: Verdict, halt: str) -> tuple[str, ...]:
    return fence("halt reason", f"Halt: {RepairHalt(halt, verdict.stall).notice}"), *failure_lines(verdict)


def failure_lines(verdict: Verdict) -> tuple[str, ...]:
    attempt = TaskAttempt.objects.filter(pk=verdict.anchor_pk).first()
    if attempt is None:
        return ()
    error = attempt.error.strip()[:_ERROR_EXCERPT] or "(no error text)"
    return (
        f"Failure fingerprint: {attempt.error_fingerprint or 'none'} ({attempt.failure_kind or 'unclassified'})",
        "Last error:",
        fence("last attempt error", error),
    )
