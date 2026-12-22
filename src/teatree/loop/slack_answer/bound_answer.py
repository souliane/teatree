from collections.abc import Callable

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import DeferredQuestion, PendingChatInjection, SessionCommand
from teatree.core.models.thread_binding import slack_command_id
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.slack_answer.coalescing import _Unit
from teatree.loop.slack_answer.session_routing import (
    _command_reply,
    _mark_unit_loop_replied,
    _post_live_reply,
    _unmark_unit_loop_replied,
)


def answer_bound_question(
    backend: MessagingBackend,
    unit: _Unit,
    bound: BoundAnswer | None,
    *,
    on_done: Callable[[MessagingBackend, _Unit], None],
) -> bool:
    """Apply the unit to the queued question it answers; ``True`` when it resolved one.

    The FIRST rung, ahead of the routing read. This cycle wakes ~1s after an inbound
    event while the reply scanner runs on the slower tick, so it reaches nearly every
    owner reply first. Both share :func:`~teatree.loop.question_binding.bind_reply`, so
    either consumer binds the reply.

    Claim -> apply -> ✅, mirroring the scanner: the unit's CAS is the
    idempotency boundary, and a lost apply (a concurrent answer won) releases it
    so nothing carries a receipt for a question it did not resolve.
    """
    if bound is None:
        return False
    if not _mark_unit_loop_replied(unit, PendingChatInjection.AnswerKind.QUESTION_REPLY):
        return False
    try:
        applied = apply_bound_answer(bound, backend=backend)
    except Exception:
        _unmark_unit_loop_replied(unit)
        raise
    if not applied:
        _unmark_unit_loop_replied(unit)
        return False
    parked_task = bound.question.parked_task
    if parked_task is not None and bound.question.audience == DeferredQuestion.Audience.ADMIN_QUESTION:
        command, _ = SessionCommand.objects.get_or_create(
            command_id=slack_command_id(unit.overlay, unit.channel, unit.slack_ts),
            defaults={
                "ticket_id": parked_task.ticket_id,
                "task_id": parked_task.pk,
                "text": unit.text,
                "outcome": "answered_resume",
            },
        )
        if not _post_live_reply(backend, unit, _command_reply(command)):
            msg = "resume-path receipt was not confirmed by Slack"
            raise RuntimeError(msg)
    for row in unit.rows:
        row.observe_confirmed_loop_reply()
    on_done(backend, unit)
    return True
