import logging
import re
from collections.abc import Collection
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

from teatree.agent_sandbox.push_address import own_project, worktree_address_refusal
from teatree.config.branch_namespace import automatic_branch, branch_prefix
from teatree.core import backend_factory
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.forge_pr_probe import probe_open_pr
from teatree.core.intake.ticket_kind_classification import classify_ticket_kind
from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_pr
from teatree.core.worktree.path_lookup import match_worktree_by_path
from teatree.forge_client.carried_branch_read import CarriedBranchUnreadError, carried_refusal
from teatree.forge_writer.rules.push import UNPARSEABLE_REFUSAL
from teatree.forge_writer.rules.push_destination import ruled_destination
from teatree.forge_writer.rules.ruled import UNPARSEABLE_REMOTE, is_ruled_project, ruled_address
from teatree.started_tickets.title_shape import conventional_subject
from teatree.utils import git_run
from teatree.utils.default_branches import NON_FEATURE_BRANCHES
from teatree.utils.git_containment.mirror import MirrorRefusalError
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from teatree.utils.git_remote_ops import configured_remote_url
from teatree.utils.pr_branch_index import UnreadableRequestIndexError, branch_requests
from teatree.utils.run import CommandFailedError
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

SLUG_LENGTH = 40
_KIND = re.compile(r"(?:\d+-)?(?P<kind>[a-z]+)-")


class OpenRequestUnknownError(Exception):
    def __init__(self, branch: str, cause: object = "") -> None:
        because = f": {cause}" if cause else ""
        super().__init__(
            f"the forge could not say whether {branch} carries an open merge request; nothing is pushed{because}"
        )


@dataclass(frozen=True, slots=True)
class FactoryBranch:
    number: str
    rest: str


def parse_factory_branch(branch: str) -> FactoryBranch | None:
    parsed = automatic_branch(branch)
    return FactoryBranch(parsed["number"], parsed["rest"]) if parsed else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")[:SLUG_LENGTH]


def branch_kind(branch: str) -> str:
    """The change type a ticket branch names, ``<prefix><number>-<type>-<slug>`` with prefix and number optional."""
    match = _KIND.match(branch.strip().removeprefix(branch_prefix()))
    return match["kind"] if match else ""


def factory_branch_name(*, ticket_number: str, description: str, types: Collection[str] = ()) -> str:
    title = description.strip()
    if match := conventional_subject(title, types):
        kind, title = match["type"].lower(), f"{match['scope'] or ''} {match['rest']}"
    else:
        kind = "fix" if classify_ticket_kind(title=title) == Ticket.Kind.FIX else "feat"
    return f"{branch_prefix()}{ticket_number}-{kind}-{_slug(title) or 'ticket'}"


def _recorded_requests(row: Worktree, repository_url: str, *, strict: bool = False) -> tuple[str, str]:
    try:
        return branch_requests(row.ticket.extra or {}, row.branch, repository_url=repository_url, strict=strict)
    except UnreadableRequestIndexError as exc:
        raise CarriedBranchUnreadError(row.branch, exc) from exc


def _written_by_us(row: Worktree, url: str) -> bool:
    try:
        host = backend_factory.code_host_for_repo_from_overlay(row.worktree_path)
        if host is None:
            return False
        require_self_authored_pr(host=host, pr_url=url)
    except (BackendResolutionError, ExternalIssueRefusedError):
        return False
    return True


def _ours(row: Worktree, url: str, *, open_on_the_forge: bool = False, verified_pending: bool = False) -> bool:
    ref = pr_ref_from_url(url)
    if ref is None:
        return False
    rows = PullRequest.objects.live().filter(ticket__role=Ticket.Role.AUTHOR).of_request(ref)
    holders = set(rows.values_list("ticket_id", flat=True))
    if not holders:
        return (verified_pending and row.ticket.role == Ticket.Role.AUTHOR) or (
            open_on_the_forge and _written_by_us(row, url)
        )
    return row.ticket_id in holders


def checkout_row(path: str, branch: str) -> Worktree | None:
    row = match_worktree_by_path(path)
    return row if row is not None and row.branch == branch else None


def carried_address(row: Worktree, address: ForgeAddress) -> str:
    """The guard's key for *address* while the forge confirms *row*'s branch the source of its ticket's open request.

    ``""`` when it does not, :class:`CarriedBranchUnreadError` when the forge cannot be read.
    """
    if row.branch in NON_FEATURE_BRANCHES or not (key := ruled_address([address.url])):
        return ""
    if mismatch := worktree_address_refusal(row.worktree_path, repo_path=row.repo_path, address=address):
        raise CarriedBranchUnreadError(row.branch, mismatch)
    recorded, pending = _recorded_requests(row, address.url, strict=True)
    waiting = None
    for url in dict.fromkeys(filter(None, (recorded, pending))):
        try:
            refusal = carried_refusal(row.worktree_path, address=address.url, branch=row.branch, request_url=url)
        except CarriedBranchUnreadError as unread:
            waiting = waiting or unread
            continue
        if refusal:
            continue
        if _ours(row, url, verified_pending=url != recorded):
            return key
        waiting = waiting or CarriedBranchUnreadError(
            row.branch, "no live author row confirms the recorded request for this ticket"
        )
    if waiting is not None:
        raise waiting
    return ""


def ruled_push_address(forge: ForgeGit, row: Worktree) -> ForgeAddress | None:
    project = ruled_destination(git_run.replace_free_runner(forge.checkout), [forge.destination])
    if project == UNPARSEABLE_REMOTE:
        raise CarriedBranchUnreadError(row.branch, UNPARSEABLE_REFUSAL)
    try:
        address = forge.push_address()
    except MirrorRefusalError as refused:
        if project or (
            not configured_remote_url(forge.checkout, forge.remote) and is_ruled_project(own_project(row.repo_path))
        ):
            raise CarriedBranchUnreadError(row.branch, refused) from refused
        return None
    if ruled_address([address.url]):
        return address
    if project:
        raise CarriedBranchUnreadError(row.branch, UNPARSEABLE_REFUSAL)
    return None


def _keeps_its_name(row: Worktree) -> bool:
    if row.branch in NON_FEATURE_BRANCHES:
        return False
    try:
        if (address := ruled_push_address(ForgeGit(row.worktree_path), row)) is not None:
            return bool(carried_address(row, address))
    except CarriedBranchUnreadError as unread:
        raise OpenRequestUnknownError(row.branch, unread) from unread
    recorded, _ = _recorded_requests(row, configured_remote_url(row.worktree_path))
    if recorded and _ours(row, recorded):
        return True
    probe = probe_open_pr(row.worktree_path, row.branch)
    if probe.is_unknown:
        raise OpenRequestUnknownError(row.branch)
    return probe.is_found and _ours(row, probe.url, open_on_the_forge=True)


def factory_branch_of(row: Worktree) -> str:
    """The branch to push: the carried name while its open merge request is this ticket's, else the factory name.

    ``""`` when the rename failed; :class:`OpenRequestUnknownError` while the forge cannot say whose request it is.
    """
    if row.branch.startswith(branch_prefix()) or _keeps_its_name(row):
        return row.branch
    ticket, old = row.ticket, row.branch
    description = str((ticket.extra or {}).get("description") or ticket.short_description)
    try:
        named_by = get_overlay_for_ticket(ticket).branch_name or factory_branch_name
    except ImproperlyConfigured:
        named_by = factory_branch_name
    renamed = named_by(ticket_number=ticket.ticket_number, description=description)
    try:
        row.rename_branch(old, renamed)
    except CommandFailedError:
        logger.warning("Ticket %s: %s could not be renamed to %s", ticket.pk, old, renamed, exc_info=True)
        return ""
    logger.info("Ticket %s: renamed %s to %s so the factory may push it", ticket.pk, old, renamed)
    return renamed
