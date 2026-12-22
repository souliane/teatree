"""The approver an admin's coordinating run records: that admin, for a merge request their own words link.

The binding is the Slack listener's own (:func:`~teatree.core.answering.on_behalf_order.order_targets`): their message,
then their earlier messages in its thread and the messages they link, then what the thread is about.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.agent_sandbox.on_behalf_argv import AUTHORIZE, refusal
from teatree.core.answering.coordinator_actions import unquoted_words
from teatree.core.answering.on_behalf_order import AdminOrder, order_targets
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.modelkit.merge_order import OnBehalfOrder, named_links
from teatree.core.models import Task
from teatree.core.models.asker import asker_is_admin
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.types import SlackAnswerContext

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.types import RawAPIDict


def approver_fields(targets: Sequence[str], _options: Mapping[str, str], run_task: int) -> list[str]:
    """``--approver`` naming the admin the run answers, once their words link the merge request *targets* names."""
    task = Task.objects.select_related("ticket").filter(pk=run_task).first()
    context = task.slack_answer_context() if task is not None else SlackAnswerContext()
    if task is None or not asker_is_admin(context) or not (admin := context.get("asker_id")):
        reason = "the run answers no admin, so it records no admin's approval"
        raise refusal(AUTHORIZE, reason)
    (scope,) = targets
    if canonical_on_behalf_target(scope) not in _linked_by_his_words(task.ticket.overlay, admin, context):
        reason = f"{scope} is no merge request the admin's own words link, so their yes is not recorded for it"
        raise refusal(AUTHORIZE, reason)
    return ["--approver", f"slack:{admin}"]


def _linked_by_his_words(overlay: str, admin: str, context: SlackAnswerContext) -> set[str]:
    text = context.get("question", "")
    thread = context.get("slack_ts", "")
    said_at = (context.get("coalesced_ts") or [thread])[-1]
    order = AdminOrder(admin, context.get("channel", ""), said_at, thread, text)
    asked = OnBehalfOrder(frozenset(), named_links(unquoted_words(text)))
    found = order_targets(overlay, _AdminSlack(overlay), order, asked)
    return {canonical_on_behalf_target(url) for url in found.own.urls}


@dataclass(frozen=True, slots=True)
class _AdminSlack:
    """The admin's Slack, opened only to read a message they linked; their own words need none."""

    overlay: str

    def fetch_message(self, *, channel: str, ts: str) -> "RawAPIDict":
        return self._backend().fetch_message(channel=channel, ts=ts)

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> "list[RawAPIDict]":
        return self._backend().fetch_thread_replies(channel=channel, thread_ts=thread_ts)

    def _backend(self) -> "MessagingBackend":
        if (backend := messaging_from_overlay(self.overlay or None)) is None:
            reason = "no Slack connection reads the message the admin linked, so their yes is not recorded"
            raise refusal(AUTHORIZE, reason)
        return backend


__all__ = ["approver_fields"]
