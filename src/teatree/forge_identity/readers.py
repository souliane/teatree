"""Which login reads a repository, for git's credential helper and for a process that hands git its login itself."""

import logging
import sys
from collections.abc import Callable
from urllib.parse import urlsplit

from teatree.config.repos_row import RepoAction
from teatree.deployment_mode import holds
from teatree.forge_identity import Action, Identity, Refusal, resolve, resolve_reads_only
from teatree.forge_identity.agreements import active_exceptions
from teatree.utils.forge import FORGE_HOSTS, PUSH_TOKEN_ENV
from teatree.utils.repo_argument import project_of_repo_argument

logger = logging.getLogger(__name__)


def read_login(url: str) -> dict[str, str]:
    """The environment that logs a git read of the GitHub repository at *url* in with what git's helper answers."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != FORGE_HOSTS["github"]:
        return {}
    identity = github_reader(project_of_repo_argument(url))
    return {} if identity is None else {PUSH_TOKEN_ENV["github"]: identity.credential().value()}


def github_reader(slug: str) -> Identity | None:
    # Only a credential proven unable to write: a GitHub push logs in with its lane's token alone.
    if slug.count("/") != 1:
        sys.stderr.write(f"no GitHub read login for {slug or 'an unnamed repository'}\n")
        return None
    if refusal := RepoAction.READ.refusal(slug, forge="github"):
        sys.stderr.write(f"{refusal}\n")
        return None
    # A personal instance has one login, its person's own, and reads with it.
    return reading_pick(slug, "github", resolve if holds("one_github_login") else resolve_reads_only)


def reading_pick(path: str, forge: str, pick: Callable[..., Identity]) -> Identity | None:
    """The ladder's reading *pick* for *path*, its grant recorded by the ladder; else nothing."""
    try:
        identity = pick(path, Action.READ, forge=forge)
    except Refusal:
        if not any(row.repo == path and "hook_clone" in row.actions for row in active_exceptions()):
            return None
        try:
            identity = pick(path, Action.HOOK_CLONE, forge=forge)
        except Refusal as exc:
            logger.warning("%s", exc)
            return None
        logger.info(identity.label)
    return identity
