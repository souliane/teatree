"""Verify every current criterion on the live default tree of each recorded work repository."""

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from teatree.core.forge_url import is_forge_url
from teatree.core.gates.issue_coverage import acceptance_items, read_ticket_issue, stated_texts, uncovered
from teatree.core.intake.forge_payload import body_of
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models import Rubric, Ticket
from teatree.core.models.rubric_delivery import repository_key, tree_signature
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.worktree.clone_paths import matching_clone
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_remote_ops import remote_url
from teatree.utils.git_run import replace_free_runner

if TYPE_CHECKING:
    from teatree.core.models import RubricCriterion
    from teatree.types import RawAPIDict


class DeliveryConfigurationError(Exception):
    """A configuration fault no later read repairs: delivery cannot be verified until it is corrected."""


def _matches(criterion: "RubricCriterion", repository: str, checkout: str, tip: str) -> bool:
    record = criterion.delivery.get(repository)
    if not record or record["text_hash"] != criterion.text_hash:
        return False
    paths = record["dependencies"]
    expected = record["signature"] or tree_signature(checkout, record["reviewed"], paths)
    return bool(expected) and expected == tree_signature(checkout, tip, paths)


def _checkouts(ticket: Ticket, project: str, names: list[str]) -> Iterator[str]:
    for row in ticket.worktrees.all():
        if row.claims_a_path and row.repo_path in names and not row.is_stale:
            yield row.checkout_path
    if clone := matching_clone(project):
        yield str(clone)


def _landed_on(checkout: str, landed: str, tip: str) -> bool:
    return bool(landed) and replace_free_runner(checkout)("merge-base", "--is-ancestor", landed, tip)[0] == 0


def _verified_tip(
    ticket: Ticket, project: str, names: list[str], criteria: "list[RubricCriterion]", landed: str
) -> str:
    overlay = get_overlay_for_ticket(ticket)
    declared = {repository_key(address) for name in names if (address := overlay.repo_clone_url(name))}
    if len(declared) != 1 or not (repository := declared.pop()):
        msg = f"No unique forge repository configured for {project}"
        raise DeliveryConfigurationError(msg)
    if not all(repository in item.delivery for item in criteria):
        return ""
    checkouts = [path for path in _checkouts(ticket, project, names) if repository_key(remote_url(path)) == repository]
    if not checkouts:
        msg = f"No checkout of {repository} for {project}"
        raise DeliveryConfigurationError(msg)
    for checkout in checkouts:
        if tip := ForgeGit(checkout).default_tip().usable:
            at = landed if _landed_on(checkout, landed, tip) else tip
            return at if all(_matches(item, repository, checkout, at) for item in criteria) else ""
    msg = f"No readable default tree for {project}"
    raise ValueError(msg)


def verified_default_heads(
    ticket: Ticket, read: Callable[[str, Callable[[], object]], object], *, issue: "RawAPIDict", landed: str = ""
) -> dict[str, str]:
    """Each project's verified head: its default tip, or *landed* on it, whose proof needs no whole-issue criterion."""
    rubric = Rubric.objects.active_for_ticket(ticket)
    if rubric is None or not ticket.repos or not (criteria := list(rubric.criteria)):
        return {}
    if is_forge_url(ticket.issue_url):
        description = body_of(issue)
        if not description or issue.get("state") not in {"open", "opened", "closed"}:
            return {}
        if uncovered(acceptance_items(description) or (() if landed else (description,)), stated_texts(ticket)):
            return {}
    identity = project_repo_identity_for_ticket(ticket)
    result: dict[str, str] = {}
    for name in identity.distinct(ticket.repos):
        project = identity.canonical(name)
        aliases = [alias for alias, path in identity.project_paths.items() if path == project]
        names = [name, project, *aliases]
        tip = read(
            f"the default branch of {project}",
            lambda project=project, names=names: _verified_tip(ticket, project, names, criteria, landed),
        )
        if not isinstance(tip, str) or not tip:
            return {}
        result[project] = tip
    return result


def delivered_on_default_branch(ticket: Ticket, issue: "RawAPIDict | None" = None, *, landed: str = "") -> bool:
    """Whether every current criterion holds on each recorded default tree; a failed read or fault raises."""
    if issue is None and is_forge_url(ticket.issue_url):
        issue = read_ticket_issue(ticket).payload
    return bool(verified_default_heads(ticket, lambda _what, call: call(), issue=issue or {}, landed=landed))
