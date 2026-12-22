"""An e2e task whose change needs no run ends before its slot signs in, and its reason is the evidence on the ticket."""

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.evidence.e2e_need import assessed_at_heads
from teatree.core.evidence.e2e_need_record import E2eNeedUnassessableError, record_e2e_need
from teatree.core.modelkit.phases import E2E_PHASE, normalize_phase
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.utils.run import CommandFailedError

NOT_APPLICABLE = "e2e not applicable:"


def e2e_exemption_of(task: Task) -> str:
    """Why the e2e task needs no run, its change assessed first when the paths cannot judge it and nothing has yet."""
    if normalize_phase(task.phase) != E2E_PHASE:
        return ""
    ticket = Ticket.objects.get(pk=task.ticket_id)
    if (exemption := ticket.e2e_exemption()) or assessed_at_heads(ticket):
        return exemption
    try:
        record_e2e_need(ticket)
    except (E2eNeedUnassessableError, CommandFailedError, OSError):
        return ""
    return Ticket.objects.get(pk=task.ticket_id).e2e_exemption()


def not_applicable(task: Task, exemption: str) -> TaskAttempt | None:
    if not exemption:
        return None
    evidence = f"{NOT_APPLICABLE} {exemption}"
    Ticket.objects.get(pk=task.ticket_id).append_context(evidence)
    result = {"summary": evidence, "tests_run": [], "tests_passed": [], "needs_user_input": False}
    return record_result_envelope(task, result, phase=E2E_PHASE)
