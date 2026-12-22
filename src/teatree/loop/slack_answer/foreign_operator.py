"""A sender nobody registered is refused once, in the thread it wrote in, and no model reads its words."""

from typing import TYPE_CHECKING

from teatree.core.models import PendingChatInjection
from teatree.loop.slack_answer.session_routing import _post_bound_reply

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.loop.slack_answer.coalescing import _Unit
    from teatree.loop.slack_answer.cycle import SlackAnswerReport

UNKNOWN_ASKER_REFUSAL = "I only answer people the factory knows. Ask an admin to register you, then write again."


def refuse_unknown_asker(backend: "MessagingBackend", unit: "_Unit", report: "SlackAnswerReport") -> None:
    _post_bound_reply(backend, unit, report, UNKNOWN_ASKER_REFUSAL, kind=PendingChatInjection.AnswerKind.ACK)
