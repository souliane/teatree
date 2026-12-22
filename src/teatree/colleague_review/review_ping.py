"""The review ping: its text, its mention checks and our own Slack identities.

Who is engaged, and so named, is decided in ``teatree.core.review.review_channel`` only.
"""

import functools
import logging
import re
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import Protocol, cast

from teatree.backends.slack.self_identity import OwnSlackIdentity, is_self_authored, resolve_own_identity
from teatree.colleague_review.review_nag_mention import review_group_covers, review_group_mention
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ReviewRequestPost
from teatree.core.notify_targets import resolve_user_id
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

_MENTION = re.compile(r"<(?:@|!subteam\^)([A-Za-z0-9_]+)(?:\|[^>]*)?>")
# The self ids are read once and serve every ping of a tick.
_TICK_SECONDS = 120


class MentionlessPingError(RuntimeError):
    def __init__(self, text: str) -> None:
        super().__init__(f"refusing a review ping that mentions nobody: {text!r}")


class _Slack(Protocol):
    def auth_test(self) -> RawAPIDict: ...
    def get(self, method: str, params: dict[str, str | int]) -> RawAPIDict: ...
    def resolve_usergroup_id(self, handle: str) -> str: ...


@dataclass(frozen=True, slots=True)
class SlackPeople:
    """The identities (owner, bot) whose messages in a review thread are ours."""

    ours: tuple[OwnSlackIdentity, ...]

    @property
    def self_ids(self) -> frozenset[str]:
        return frozenset(known for identity in self.ours for known in (identity.user_id, identity.bot_id) if known)

    def is_ours(self, message: object) -> bool:
        return isinstance(message, dict) and any(
            is_self_authored(cast("RawAPIDict", message), identity) for identity in self.ours
        )


def mentions_someone(text: str) -> bool:
    return _MENTION.search(text) is not None


def mentioned_ids(text: str) -> set[str]:
    return set(_MENTION.findall(text))


def require_mention(text: str) -> str:
    if not mentions_someone(text):
        raise MentionlessPingError(text)
    return text


def slack_people(slack: _Slack) -> SlackPeople | None:
    """This tick's own identities; ``None`` when the owner's id is unknown, so no one can be told apart from them."""
    return _people(slack, int(time.monotonic() // _TICK_SECONDS))


@functools.lru_cache(maxsize=1)
def _people(slack: _Slack, _tick: int) -> SlackPeople | None:
    owner = _owner_slack_id()
    if not owner:
        logger.warning("review ping: the owner's Slack id is unknown, so only the review group is pinged")
        return None
    bot = resolve_own_identity(cast("MessagingBackend", slack))
    return SlackPeople(ours=(OwnSlackIdentity(user_id=owner, bot_id=""), *([bot] if bot else [])))


def review_nag_text(
    *, overlay: str, post: ReviewRequestPost, messaging: MessagingBackend, identities: Collection[str]
) -> str:
    """The nag's text for a thread nobody engaged with: the review group.

    When someone reacted, replied or reviewed, the scanner names them itself (``review_channel.engaged_slack_ids``).
    """
    del identities
    if overlay != FACTORY_OVERLAY or not review_group_covers(post.slack_channel_id):
        return ""
    mention = review_group_mention(overlay, messaging, post.slack_channel_id)
    return require_mention(f"{mention} :pray:".strip())


def _owner_slack_id() -> str:
    try:
        return resolve_user_id()
    except Exception:
        logger.warning("review ping: cannot resolve the owner's Slack id", exc_info=True)
        return ""
