"""Away-posture lifts: approval on the two own repos; author transitions and own-MR NITs on listed repos."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, cast

from teatree.config.repos_row import RepoAction, allows
from teatree.core.colleague_actions import preset_action_name
from teatree.core.mode_resolution import colleague_action_allowed, resolve_active_mode
from teatree.on_behalf_gate import OnBehalfContext
from teatree.seam_default.registry import factory_registry_entry
from teatree.utils.gitlab_project_path import canonical_project_path

if TYPE_CHECKING:
    from typing import Any

    from teatree.core.models import Ticket

SELF_MAINTAINED_REPOS = "self_maintained_repos"
OPERATOR_ACTION = "approve"
NIT_ACTIONS = frozenset({"post_review_nit", "resolve_review_nit", "nit_follow_up_update", "nit_follow_up_labels"})
logger = logging.getLogger(__name__)
_APPROVING: ContextVar[str] = ContextVar("operator_approval_scope", default="")
_REACTING: ContextVar[frozenset[str]] = ContextVar("author_transition_scope", default=frozenset())


@contextmanager
def approving_as_operator(slug: str) -> Generator[None]:
    reset = _APPROVING.set(canonical_project_path(slug))
    try:
        yield
    finally:
        _APPROVING.reset(reset)


@contextmanager
def reacting_for_ticket(ticket: "Ticket") -> Generator[None]:
    repos = (
        frozenset(
            canonical_project_path(repo) for repo in cast("Any", ticket).pull_requests.values_list("repo", flat=True)
        )
        if ticket.role == ticket.Role.AUTHOR
        else frozenset()
    )
    reset = _REACTING.set(repos)
    try:
        yield
    finally:
        _REACTING.reset(reset)


def _operator_is_approving(target: str) -> bool:
    bound = _APPROVING.get()
    return bool(bound) and canonical_project_path(target) == bound


def self_maintained_repos() -> frozenset[str]:
    """The listed project paths; any malformed list, or member of one, empties the whole set so every repo blocks."""
    listed = factory_registry_entry(SELF_MAINTAINED_REPOS).get(SELF_MAINTAINED_REPOS)
    if listed is None:
        return frozenset()
    members = listed if isinstance(listed, list) else [None]
    paths = {canonical_project_path(member) if isinstance(member, str) else "" for member in members}
    if "" in paths:
        logger.error("%s=%r is not a list of project paths; no repo is self-maintained", SELF_MAINTAINED_REPOS, listed)
        return frozenset()
    return frozenset(paths)


def is_self_maintained(target: str) -> bool:
    path = canonical_project_path(target)
    return bool(path) and path in self_maintained_repos()


def _lifted_on_a_self_maintained_repo(action: str, context: OnBehalfContext | None) -> bool:
    target = context.target if context else ""
    if action == OPERATOR_ACTION:
        return _operator_is_approving(target) and allows(target, RepoAction.WRITE_AS_BOT, forge="gitlab")
    if action in NIT_ACTIONS:
        return context is not None and context.own_mr is True and is_self_maintained(target)
    if action.startswith("transition_reaction:"):
        repos = _REACTING.get()
        return bool(repos) and all(is_self_maintained(repo) for repo in repos)
    return False


def owner_voice_forbidden_on(action: str, context: OnBehalfContext | None) -> bool:
    name = preset_action_name(action, own_mr=context.own_mr if context else False)
    if colleague_action_allowed(name, when_unreadable=False):
        return False
    return resolve_active_mode().fail_open or not _lifted_on_a_self_maintained_repo(action, context)
