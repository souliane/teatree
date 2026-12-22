"""The one place an answer to the owner's Slack message is posted, and posted once."""

import hashlib
import logging
from dataclasses import dataclass

from teatree.agents.coordinator_answer_contract import repaired_reply
from teatree.agents.coordinator_capabilities import capabilities_for
from teatree.agents.withheld_answer import withhold_refused_answer
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.modelkit.db_retry import retry_on_locked
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import OutboundClaim, PendingChatInjection, SessionCommand, Task
from teatree.core.notify_ledger import coordinator_reply_key, record_outbound_claim
from teatree.core.on_behalf_egress import OnBehalfSlackEgress
from teatree.core.owner_dm.admin_post_contract import AdminPostRefusedError
from teatree.core.owner_dm.dashboard_channel import messaging_for_channel
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

#: Tries of the answered stamp after a confirmed post (each waits the control database lock timeout).
ANSWER_STAMP_ATTEMPTS = 3

#: The task's own Slack-origin key holding the identity of the last answer it posted.
LAST_ANSWER_KEY = "last_answer"


def _answered_key(channel: str, answered_ts: str, task_pk: int, identity: str) -> str:
    return f"coordinator-answered:{channel}:{answered_ts}:{task_pk}:{identity}"


@dataclass(frozen=True, slots=True)
class AnswerThread:
    """The Slack message a turn's answer is threaded under; no message posts it top-level, no channel nowhere."""

    channel: str
    slack_ts: str
    command_id: str = ""
    exact_message: bool = False

    @classmethod
    def of_message(cls, message: PendingChatInjection, command_id: str) -> "AnswerThread":
        return cls(message.channel, message.slack_ts, command_id, exact_message=True)

    @classmethod
    def of_command(cls, command: SessionCommand) -> "AnswerThread":
        return cls(command.answer_channel, command.answer_thread_ts, command.command_id)

    @classmethod
    def top_level(cls, channel: str) -> "AnswerThread":
        """A message of its own in *channel*: the answer of a turn no message of that channel started."""
        return cls(channel, "")

    def posted_by(self, task: Task) -> bool:
        keys = {self.receipt_key(task)}
        if self.exact_message:
            keys.add(_answered_key(self.channel, self.slack_ts, task.pk, ""))
        return OutboundClaim.objects.filter(idempotency_key__in=keys).exists()

    def receipt_key(self, task: Task) -> str:
        if self.command_id:
            return f"coordinator-command-answered:{self.command_id}"
        return _answered_key(self.channel, self.slack_ts, task.pk, "")

    @staticmethod
    def channel_of(task: Task, message: "AnswerThread | None") -> str:
        """The channel an answer goes to: the named message's, else the one *task* was asked in."""
        return message.channel if message else str(task.slack_answer_context().get("channel") or "").strip()


NO_THREAD = AnswerThread("", "")


def post_owner_answer(task: Task, text: str, message: AnswerThread | None = None, *, answer: str = "") -> bool:
    """Send *text* as a threaded reply to the owner's *message* (else the task's own); ``True`` if sent.

    The task's Slack origin (``Task.slack_origin`` over an older ticket's ``extra["slack_answer"]``) gives the
    ``channel`` and the thread ``slack_ts``; the agent-returned ``thread_ref`` is advisory only. In a card thread
    that ``slack_ts`` is the card's root and the owner's own message is in the task's ``coalesced_ts``, so the
    "already answered" check and the stamp cover every message the reply answers, not only the thread root.

    Two homes deliver a coordinator answer: ``deliver_answer`` (a turn's end and the run's final answer, decorated
    with notes) and the ``coordinator_reply`` tool. *answer* is the undecorated answer: a call without an explicit
    *message* whose answer this task already posted is skipped, so the recorder never repeats what a turn end
    delivered.

    Returns ``False`` (the caller falls back to the approval path, losing nothing) when the coordinates are
    incomplete, no messaging backend resolves, or the post does not confirm ``ok``. A message already answered is
    not posted again and returns ``True`` so no approval card opens for it.
    """
    from teatree.core.backend_factory import messaging_from_overlay

    slack_answer = task.slack_answer_context()
    channel = AnswerThread.channel_of(task, message)
    thread_ts = message.slack_ts if message else str(slack_answer.get("slack_ts") or "").strip()
    top_level = message is not None and not message.slack_ts
    if not channel or not (thread_ts or top_level):
        return False
    command_reply = message is not None and bool(message.command_id)
    answered = frozenset()
    if not top_level and (message is None or message.exact_message or not command_reply):
        answered = _answered_messages(task, thread_ts, explicit=message is not None)
    identity = _answer_identity(answer or text)
    held_key = (
        message.receipt_key(task)
        if message is not None and (command_reply or not top_level)
        else _answered_key(channel, max(answered, default=""), task.pk, identity)
    )
    if (
        _already_answered(answered)
        or (message is None and _last_answer(task) == identity)
        or (
            message.posted_by(task)
            if message is not None and not top_level
            else OutboundClaim.objects.filter(idempotency_key=held_key).exists()
        )
    ):
        logger.info("owner answer skipped: the message at ts=%s is already answered", thread_ts)
        return True
    backend = messaging_for_channel(
        channel, task.ticket.overlay, lambda overlay: messaging_from_overlay(overlay or None)
    )
    if backend is None:
        return False
    resp = _sent(backend, task, (channel, thread_ts), repaired_reply(text, channel=channel))
    if resp is True:
        return True
    if not isinstance(resp, dict) or resp.get("ok") is not True:
        return False
    posted_ts = str(resp.get("ts") or "")
    record_outbound_claim(idempotency_key=held_key, target_url="", channel=channel, posted_ts=posted_ts)
    if posted_ts and is_coordinating(task.phase):
        key = coordinator_reply_key(channel, posted_ts)
        record_outbound_claim(idempotency_key=key, target_url="", channel=channel, posted_ts=posted_ts)
    # The writes after an irreversible post may wait out a busy control database; a lost one re-posts the answer.
    retry_on_locked(lambda: _record_posted(task, answered, identity), attempts=ANSWER_STAMP_ATTEMPTS)
    return True


def _sent(backend: MessagingBackend, task: Task, where: tuple[str, str], text: str) -> RawAPIDict | bool:
    """The post's answer; ``False`` when Slack failed, ``True`` when the contract withheld it and a page went out."""
    channel, thread_ts = where
    try:
        return _post(backend, task, channel, thread_ts, text)
    except AdminPostRefusedError as refused:
        withhold_refused_answer(task, text, refused)
        return True
    except Exception:  # noqa: BLE001 — a Slack failure falls back to the approval path, never drops the reply
        return False


def _post(backend: MessagingBackend, task: Task, channel: str, thread_ts: str, text: str) -> RawAPIDict:
    """A message of its own, or a coordinating run's answer for anyone but an admin, speaks as the bot."""
    if not thread_ts or (is_coordinating(task.phase) and capabilities_for(task.slack_answer_context()).replies_as_bot):
        return OnBehalfSlackEgress(backend).post_as_bot(
            channel=channel, text=text, thread_ts=thread_ts, target=channel, action="coordinator_answer"
        )
    return backend.post_reply(channel=channel, ts=thread_ts, text=text)


def _record_posted(task: Task, answered: frozenset[str], identity: str) -> None:
    task.merge_slack_origin(**{LAST_ANSWER_KEY: identity})
    _stamp_answered(answered)


def _answered_messages(task: Task, thread_ts: str, *, explicit: bool) -> frozenset[str]:
    """The messages one reply answers: the named one, else the thread root and the task's own coalesced messages."""
    if explicit:
        return frozenset({thread_ts})
    own = task.slack_origin if isinstance(task.slack_origin, dict) else {}
    return frozenset({thread_ts, *(str(ts) for ts in own.get("coalesced_ts") or ())} - {""})


def _already_answered(answered: frozenset[str]) -> bool:
    rows = PendingChatInjection.objects.filter(slack_ts__in=answered)
    return rows.exists() and not rows.filter(answered_at__isnull=True).exists()


def _stamp_answered(answered: frozenset[str]) -> None:
    for ts in sorted(answered):
        PendingChatInjection.agent_answered_question(ts)


def _last_answer(task: Task) -> str:
    stored = Task.objects.filter(pk=task.pk).values_list("slack_origin", flat=True).first()
    return str(stored.get(LAST_ANSWER_KEY) or "") if isinstance(stored, dict) else ""


def _answer_identity(answer: str) -> str:
    return hashlib.sha256(answer.strip().encode()).hexdigest()[:16]
