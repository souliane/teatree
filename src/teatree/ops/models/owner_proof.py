import datetime as dt
import logging
from dataclasses import dataclass
from enum import StrEnum

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.core.notify_targets import resolve_user_id
from teatree.ops.models.operator import Operator

logger = logging.getLogger(__name__)


class NotOwnerProofError(Exception):
    """The word offered is not the owner's, or does not answer the thing it claims to answer."""


class ProofKind(StrEnum):
    CARD = "card"
    OWNER_MESSAGE = "owner_message"
    GRANT = "grant"


def _core_owner_id() -> str:
    try:
        return resolve_user_id()
    except Exception:
        logger.exception("the owner's Slack id could not be resolved, so no owner proof holds")
        return ""


@dataclass(frozen=True, slots=True)
class OwnerProof:
    """Something the owner said or granted: only this lets a version in force change or an ask close."""

    kind: ProofKind
    ref: str
    slack_id: str
    at: dt.datetime

    @classmethod
    def from_direct_message(cls, row: PendingChatInjection) -> "OwnerProof":
        return cls(kind=ProofKind.OWNER_MESSAGE, ref=row.slack_ts, slack_id=row.user_id, at=row.received_at)

    @classmethod
    def from_answered_card(cls, question: DeferredQuestion) -> "OwnerProof":
        if question.answered_at is None or not question.answered_on_owner_channel:
            msg = f"question {question.pk} was not answered on an owner channel"
            raise NotOwnerProofError(msg)
        return cls(kind=ProofKind.CARD, ref=str(question.pk), slack_id=_core_owner_id(), at=question.answered_at)

    def require(self, *, after: dt.datetime | None = None) -> None:
        admins = Operator.objects.admin_slack_ids()
        if self.slack_id not in admins or _core_owner_id() not in admins:
            msg = (
                f"{self.kind}:{self.ref} is not from an admin: its sender and core's configured id must both be admins"
            )
            raise NotOwnerProofError(msg)
        if after is not None and self.at < after:
            msg = f"{self.kind}:{self.ref} predates what it answers, so it cannot answer it"
            raise NotOwnerProofError(msg)
