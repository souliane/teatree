"""Every free-text column of a table that names a chat message says how long its words are kept."""

from django.apps import apps
from django.db import models
from django.test import TestCase

from teatree.core.models import ReplyDispatch, SendAudit
from teatree.core.retention import prune

_KEPT_AS_THE_DECISION = "kept: the question, its options and the answer are the decision record"
_GOES_WITH_ITS_EVENT = prune.INCOMING_EVENT_TABLE

#: Column -> the retention lane that removes or blanks it, or why the words stay.
RULES: dict[str, str] = {
    "BotPing.text": prune.SENT_TEXT_TABLE,
    "BotPing.error_message": prune.PING_PAYLOAD_TABLE,
    "DashboardPost.text": prune.DASHBOARD_POST_TABLE,
    "DeferredQuestion.question": _KEPT_AS_THE_DECISION,
    "DeferredQuestion.options_json": _KEPT_AS_THE_DECISION,
    "DeferredQuestion.answer_text": _KEPT_AS_THE_DECISION,
    "DeferredQuestion.dismissed_reason": _KEPT_AS_THE_DECISION,
    "IncomingEvent.parent_text": prune.INCOMING_EVENT_TABLE,
    "IncomingEvent.body": prune.INCOMING_EVENT_TABLE,
    "IncomingEvent.last_error": prune.INCOMING_EVENT_TABLE,
    "PendingChatInjection.text": prune.PENDING_DM_TABLE,
    "RedCardSignal.offending_message_text": prune.SIGNAL_TEXT_TABLE,
    "RedCardSignal.signal_text": prune.SIGNAL_TEXT_TABLE,
    "ReplyDispatch.body": _GOES_WITH_ITS_EVENT,
    "ReplyDispatch.error_message": _GOES_WITH_ITS_EVENT,
    "SendAudit.payload_summary": prune.SENT_SUMMARY_TABLE,
    "SessionCommand.text": prune.COMPLETED_TASK_TABLE,
    "SessionCommand.reservation_claim": "kept: the claim generation that reserved the delivery, no message words",
}


def _names_a_chat_message(model: type[models.Model]) -> bool:
    return any(
        isinstance(field, models.CharField) and field.name.endswith("_ts") for field in model._meta.concrete_fields
    )


def _chat_text_columns() -> set[str]:
    carrying = {model for model in apps.get_app_config("core").get_models() if _names_a_chat_message(model)}
    return {
        f"{model.__name__}.{field.name}"
        for model in carrying | {SendAudit, ReplyDispatch}
        for field in model._meta.concrete_fields
        if isinstance(field, models.TextField)
    }


class ChatTextRetentionRuleTestCase(TestCase):
    def test_every_chat_text_column_has_a_rule_and_every_rule_names_a_column(self) -> None:
        assert _chat_text_columns() == set(RULES)

    def test_a_rule_that_names_a_lane_names_one_the_schedule_runs(self) -> None:
        scheduled = {lane.table for lane in prune.plan_retention().tables}
        named = {rule for rule in RULES.values() if not rule.startswith("kept:")}
        assert named <= scheduled
