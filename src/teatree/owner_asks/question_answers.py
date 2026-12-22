import logging
from dataclasses import dataclass
from enum import StrEnum
from functools import cache

from django.apps import apps
from django.db import DatabaseError

from teatree.core.notify_targets import resolve_user_id
from teatree.types import AskerLevel

logger = logging.getLogger(__name__)


@cache
def warn_no_owner_id() -> None:
    logger.warning("no Slack owner id resolves, so no owner reply or tap binds to a question")


def _delivered_to_id() -> str | None:
    try:
        return resolve_user_id()
    except Exception:
        logger.warning("the Slack owner id could not be resolved, so it binds no owner reply or tap", exc_info=True)
        return None


def owner_slack_id(backend: object) -> str:
    if own := str(getattr(backend, "user_id", "") or ""):
        return own
    resolved = _delivered_to_id()
    # None is a failed resolution, already logged; "" is a resolution that found no owner.
    if resolved is not None and not resolved:
        warn_no_owner_id()
    return resolved or ""


def _registered_admin_ids() -> frozenset[str]:
    try:
        return apps.get_model("ops", "Operator").objects.admin_slack_ids()
    except DatabaseError:
        logger.warning("the operator registry cannot be read, so it binds no admin reply or tap", exc_info=True)
        return frozenset()


def accepted_owner_ids(configured: str) -> set[str]:
    admins = _registered_admin_ids() if configured else frozenset()
    return {slack_id for slack_id in (configured, _delivered_to_id(), *admins) if slack_id}


def is_owner(user_id: str, configured: str) -> bool:
    """The configured id, the id the cards are delivered to and each active admin's own id are all accepted."""
    return bool(user_id and configured) and user_id in accepted_owner_ids(configured)


def slack_asker_level(user_id: object, configured: str) -> AskerLevel:
    """An owner id that cannot be read ranks nobody, so every Slack check fails closed."""
    if not configured or not isinstance(user_id, str) or not user_id:
        return AskerLevel.UNKNOWN
    if is_owner(user_id, configured):
        return AskerLevel.ADMIN
    return apps.get_model("ops", "Operator").objects.level_of(slack_id=user_id)


def mcp_caller_level(key: str) -> AskerLevel:
    handle = key.removeprefix("gitlab:")
    return (
        apps.get_model("ops", "Operator").objects.level_of(gitlab_handle=handle)
        if handle != key
        else AskerLevel.UNKNOWN
    )


class TapOutcome(StrEnum):
    RECORDED = "recorded"
    ALREADY_CLOSED = "already-closed"
    NOT_AN_OPTION = "not-an-option"
    NO_OWNER_ID = "no-owner-id"
    NOT_THE_OWNER = "not-the-owner"
    NO_QUESTION = "no-question"
    OPTION_GONE = "option-gone"
    MALFORMED = "malformed"
    IDENTITY_UNAVAILABLE = "identity-unavailable"

    @property
    def level(self) -> int:
        expected = {TapOutcome.RECORDED, TapOutcome.ALREADY_CLOSED, TapOutcome.NOT_AN_OPTION}
        return logging.INFO if self in expected else logging.WARNING


@dataclass(frozen=True, slots=True)
class TapLog:
    owner_id: str
    root_ts: str = ""
    tapper_is_owner: bool = False

    def report(self, outcome: TapOutcome, question_pk: int | None = None) -> None:
        logger.log(
            outcome.level,
            "owner-question tap %s: question=%s ts=%s owner_configured=%s tapper_is_owner=%s",
            outcome,
            question_pk or "-",
            self.root_ts or "-",
            bool(self.owner_id),
            self.tapper_is_owner,
        )
