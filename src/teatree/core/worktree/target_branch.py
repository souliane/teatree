"""Which branch a shipped PR targets, and which ref the currency gates predict against.

Two forms of one decision, because the two consumers need different spellings:

* :func:`resolve_target_branch` returns a REMOTE-qualified ref (``origin/main``)
    for the merge-prediction gates — :func:`~teatree.core.worktree.branch_currency.sha_conflicts_with_target`
    and friends fetch the remote named by its first segment.
* :func:`resolve_pr_target_branch` returns a BARE branch name for
    :class:`~teatree.core.backend_protocols.PullRequestSpec` — GitLab's
    ``target_branch`` takes a branch, not a
    remote-qualified ref — or ``""`` to let the forge's own default branch stand.

It lives here, next to the currency gate rather than inside the ``pr create``
command package, so every producer can reach it without importing a command
module: the ship runner, the orphan-branch ``ensure-pr`` lane, and the two
``ticket clear`` pre-flights all resolve the target through this one seam.
"""

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from teatree.utils import git
from teatree.utils.git_default_branch import origin_default_branch_or_main
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models import Ticket

#: A target is already REMOTE-qualified only when it starts with a remote name.
#: The rule "contains a slash" misreads every ordinary prefixed branch name
#: (``chore/x``, ``release/1.2``, ``feat/y``) as remote-qualified and returns it
#: bare, so the gate fetches a remote that does not exist and fails OPEN.
_REMOTE_QUALIFIED_RE = re.compile(r"^(origin|upstream)/")


def qualified_target(branch: str) -> str:
    """``branch`` as a remote-qualified ref — ``origin/<branch>`` unless already one."""
    stripped = branch.strip()
    return stripped if _REMOTE_QUALIFIED_RE.match(stripped) else f"origin/{stripped}"


def bare_target(branch: str) -> str:
    """``branch`` without its remote prefix — the spelling a forge API accepts."""
    return _REMOTE_QUALIFIED_RE.sub("", branch.strip())


def _explicit_target(ticket: "Ticket | None", repo_slug: str) -> str:
    """The bare target the ticket names, or ``""``.

    ``ticket.extra['target_branch'][repo_slug]`` is the per-repo override a stacked PR sets to base on
    something other than that repo's default; the pre-repo-scope string shape remains a ticket-wide fallback.
    """
    extra = (ticket.extra or {}) if ticket is not None else {}
    overrides = extra.get("target_branch")
    if isinstance(overrides, Mapping):
        explicit = str(overrides.get(repo_slug) or "").strip()
    else:
        explicit = overrides.strip() if isinstance(overrides, str) else ""
    return bare_target(explicit) if explicit else ""


def resolve_pr_target_branch(ticket: "Ticket | None", *, repo_slug: str = "") -> str:
    """The bare branch a shipped PR must target; ``""`` defers to the forge default.

    Deliberately does NOT fall back to the local clone's idea of the default
    branch: an empty spec field lets the backend read the project's real default
    from the forge, which is the authority on it.
    """
    return _explicit_target(ticket, repo_slug)


def resolve_target_branch(ticket: "Ticket | None", repo: str) -> str:
    """The remote-qualified ref the merge-prediction gates fetch and compare against.

    Falls through to ``origin/<default>`` when the ticket names no target.
    """
    try:
        repo_slug = git.remote_slug(repo=repo)
    except (CommandFailedError, RuntimeError, ValueError):
        repo_slug = ""
    explicit = _explicit_target(ticket, repo_slug)
    if explicit:
        return qualified_target(explicit)
    return origin_default_branch_or_main(repo)
