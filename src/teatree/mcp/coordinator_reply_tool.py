"""The ``coordinator_reply`` tool: the admins' coordinator answers a message through the one poster, once each."""

from typing import TypedDict

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError

from teatree.agents.coordinator_escalation import running_task_of
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.core.answering.escalation import EscalationRefusedError
from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.models import SessionCommand, Task
from teatree.core.models.thread_binding import slack_command_id

TOOL = "coordinator_reply"


class ReplyReceipt(TypedDict):
    posted: bool
    message_ts: str


def _answering_task(identity: dict[str, str]) -> Task:
    task = running_task_of(identity, tool=TOOL)
    if not is_resident_coordinator(task):
        msg = f"only the admins' coordinator answers: the {task.phase} task {task.pk} is not it"
        raise ToolError(msg)
    return task


def _was_given(task: Task, channel: str, message_ts: str) -> bool:
    origin = task.slack_answer_context()
    given = {str(ts) for ts in task.slack_origin.get("coalesced_ts") or ()} or {str(origin.get("slack_ts") or "")}
    if channel == origin.get("channel") and message_ts in given:
        return True
    delivered = SessionCommand.objects.filter(task=task, outcome__in=SessionCommand.REACHED_THE_RUN)
    return delivered.filter(command_id=slack_command_id(task.ticket.overlay, channel, message_ts)).exists()


def _post(identity: dict[str, str], channel: str, message_ts: str, text: str) -> bool:
    from teatree.agents.owner_answer import AnswerThread, post_owner_answer

    task = _answering_task(identity)
    if not _was_given(task, channel, message_ts):
        msg = f"the message at {message_ts} in {channel} was not given to this coordinator, so it answers nothing there"
        raise ToolError(msg)
    return post_owner_answer(task, text, AnswerThread(channel, message_ts))


async def coordinator_reply(channel: str, message_ts: str, text: str) -> ReplyReceipt:
    """Answer the admin message at *message_ts* in *channel*, in its thread, as the coordinator.

    The answer goes through the one poster every coordinator answer goes through: the owner-facing contract checks it,
    and a message already answered, or the same answer sent again, posts nothing and still reports ``posted``. A
    refusal or a post that did not confirm comes back as an error, never as a success.
    """
    client = MailboxClient.from_env()
    if client is None:
        msg = f"{TOOL} is for a coordinating task bound to a live mailbox"
        raise ToolError(msg)
    identity = await client.self_identity()
    try:
        posted = await sync_to_async(_post, thread_sensitive=True)(dict(identity), channel, message_ts, text)
    except EscalationRefusedError as exc:
        raise ToolError(str(exc)) from exc
    if not posted:
        msg = f"the answer to {message_ts} was not posted: Slack did not confirm it; nothing was recorded as answered"
        raise ToolError(msg)
    return ReplyReceipt(posted=True, message_ts=message_ts)
