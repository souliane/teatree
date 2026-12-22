"""Which conversation a re-queued attempt carries: its own once it holds one, else the one it already had."""

from typing import TYPE_CHECKING

from teatree.core.modelkit.session_ids import SERVER_SESSION_ID_RE

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt


def continuation_on_requeue(task: "Task") -> str:
    """The conversation a re-queued attempt carries: its own once it has one, else the one it already had.

    Adopting SELF unconditionally strands a needs-input continuation whose run died
    before the harness opened: the owner's answer lives on the PARENT's conversation and
    this row has nothing of its own, so SELF would silently retry from scratch.

    A conversation the last run EXHAUSTED carries nothing either, and FRESH rather than the
    stored discriminator: a needs-input run that filled the window filled the parent's own
    conversation, which is the very history it was continuing. So does one the retry cannot
    continue: served by the CLI's fallback model, past the resume cap, or with no room for another prompt.
    """
    from teatree.core.modelkit.conversation_end import exhausted_the_conversation

    last_attempt = task.attempts.effective().order_by("-pk").first()
    if last_attempt is not None and (
        exhausted_the_conversation(last_attempt.error) or last_attempt.cannot_continue_its_conversation()
    ):
        # Answering FRESH is not enough on its own: the exhausted run's thread stays under this
        # pk, where the NEXT sweep's ``holds_a_conversation`` reads it back and stamps SELF.
        task.ticket.pop_task_thread(int(task.pk))
        return task.SessionContinuation.FRESH
    if holds_a_conversation(task, last_attempt):
        return task.SessionContinuation.SELF
    return task.session_continuation


def holds_a_conversation(task: "Task", last_attempt: "TaskAttempt | None") -> bool:
    """Whether the row holds a conversation to continue: a server session, one its run stored mid-run, or a thread."""
    if last_attempt is not None and SERVER_SESSION_ID_RE.match(last_attempt.agent_session_id):
        return True
    if last_attempt is None and task.session_id and SERVER_SESSION_ID_RE.match(task.session.agent_id or ""):
        return True
    return task.ticket.has_task_thread(int(task.pk))
