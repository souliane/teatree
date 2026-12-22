"""Which risky actions this instance may take: ``FACTORY_PERSONAL_ACTIONS``, a comma list of :class:`RiskyAction` names.

Unset, every action but ``merge_without_e2e`` may (the ``company`` default, so its merge runs the e2e judgement);
``none`` lists no action; ``personal`` implies the actions an instance acting as its person takes
(``deployment_mode.PERSONAL_ACTIONS``); ``all`` allows every action in either mode, so no list is in force. A name
outside the enum stops the asker with a ``ValueError``. :func:`can_act` is the one question. To opt in to a review
reminder or a merge or review-done reaction, name the action in the instance list and in the active preset.
:func:`within_ceiling` reads the same list as the ceiling of a preset's allow-list, so no preset can widen it.
"""

import logging
from collections.abc import Collection, Mapping
from enum import StrEnum

from teatree.core import colleague_actions
from teatree.deployment_mode import PERSONAL_ACTIONS_SETTING, is_personal, parse_listed
from teatree.utils.throttled_log import info_throttled

logger = logging.getLogger(__name__)


class RiskyAction(StrEnum):
    OWN_MR_REPLIES = colleague_actions.OWN_MR_REPLIES
    POST_EVIDENCE = colleague_actions.POST_EVIDENCE
    TICKET_NOTE = colleague_actions.TICKET_NOTE
    COLLEAGUE_PR_REVIEW = colleague_actions.COLLEAGUE_PR_REVIEW
    OWN_MR_MERGE = colleague_actions.OWN_MR_MERGE
    REVIEW_REQUEST_POST = colleague_actions.REVIEW_REQUEST_POST
    REVIEW_REQUEST_RESUME_POST = colleague_actions.REVIEW_REQUEST_RESUME_POST
    REVIEW_NAG_POST = colleague_actions.REVIEW_NAG_POST
    MERGE_REACTION = colleague_actions.MERGE_REACTION
    REVIEW_DONE_REACTION = colleague_actions.REVIEW_DONE_REACTION
    SOLO_MERGE = "solo_merge"
    REVIEW_PUBLISH_LIVE = "review_publish_live"
    COLLEAGUE_APPROVE = "colleague_approve"
    MERGE_WITHOUT_E2E = "merge_without_e2e"


#: What an unset list leaves out: only ``all`` or a list naming it allows it.
UNSET_LEAVES_OUT = frozenset({RiskyAction.MERGE_WITHOUT_E2E})


def _listed(env: Mapping[str, str] | None = None) -> frozenset[RiskyAction] | None:
    return parse_listed(PERSONAL_ACTIONS_SETTING, RiskyAction, env)


def can_act(action: RiskyAction, *, before_review: bool = False) -> bool:
    defaults = None if before_review else frozenset(RiskyAction) - UNSET_LEAVES_OUT
    listed = parse_listed(PERSONAL_ACTIONS_SETTING, RiskyAction, when_unset=defaults)
    allowed = listed is None or action in listed
    if not allowed:
        info_throttled(
            logger, f"personal-action:{action}", "%s is refused on this instance (%s)", action, PERSONAL_ACTIONS_SETTING
        )
    return allowed


def merges_as_the_owner() -> bool:
    """A personal instance without solo merge: its forge login is the owner's, under the owner's merge rule."""
    return is_personal() and not can_act(RiskyAction.SOLO_MERGE)


def within_ceiling(name: str) -> bool:
    """Whether a preset may allow *name*: with a list in force, only a listed action; ``*`` stays out."""
    return (listed := _listed()) is None or colleague_actions.listed_allows(listed, name)


def held_to_the_ceiling(allowed: Collection[str]) -> tuple[str, ...]:
    """The allow-list a shipped preset has on this instance: with a list in force, "every action" is the listed ones."""
    if colleague_actions.ALL_ACTIONS not in allowed or not is_restricted():
        return tuple(allowed)
    return tuple(action.name for action in colleague_actions.COLLEAGUE_ACTIONS if within_ceiling(action.name))


def is_restricted() -> bool:
    """Whether a list is in force, so a preset that allows every action would exceed it."""
    return _listed() is not None
