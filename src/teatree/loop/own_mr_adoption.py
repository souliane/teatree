"""The owner's merge request is the factory's own work: one author ticket keyed on it, on its source branch.

It is then reviewed, fixed and shipped through the same ticket, PR row and checkout as a merge request the
factory opened. A take changes nothing unless every check passes, and a refused take says why once per head.
"""

import logging
import math

from django.db import transaction
from django_fsm import TransitionNotAllowed

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core.intake.forge_payload import author_of
from teatree.core.intake.mr_source import MergeRequestSource, already_merged
from teatree.core.intake.named_row import row_is_named
from teatree.core.intake.repo_scope import identity_from_host_and_slug
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.project_repo_identity import branch_for_repository, project_repo_identity_for_ticket
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.ticket_review_admission import class_as_our_merge_request
from teatree.core.models.ticket_status import taken_as_ours_at
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.core.worktree.branch_owner import tickets_on_branch
from teatree.loop.persistence_overlay import owning_overlay
from teatree.types import RawAPIDict
from teatree.utils.git_remote import host_from_remote
from teatree.utils.throttled_log import info_throttled
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

_TAKEN_BY = "own_mr_adoption"


def take_our_merge_request(url: str, *, raw: RawAPIDict, head: str, login: str = "") -> Ticket | None:
    """The author ticket owning *url*, taking the owner's merge request as ours; ``None`` when nothing may own it."""
    from teatree.core.intake.repo_expansion import ExpansionRefusedError

    ref = pr_ref_from_url(url)
    if ref is None or already_merged(raw):
        return None
    source = MergeRequestSource.from_listing(ref, raw, head)
    try:
        with transaction.atomic():
            if not source.refusal and ref.host:
                repository = identity_from_host_and_slug(ref.host, source.repo)
                advisory_transaction_lock(f"own-mr-branch:{repository.host}/{repository.namespace}:{source.branch}")
            if (owner := PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=url)) is not None:
                if owner.role == Ticket.Role.AUTHOR:
                    if owner.issue_url == url and not source.refusal and taken_as_ours_at(owner):
                        _refresh_source(owner, source)
                    return owner
                if owner.issue_url != url:
                    return None
            owner = owner or Ticket.objects.select_for_update().filter(issue_url=url).first()
            overlay = owner.overlay if owner and owner.overlay else owning_overlay(url, "")
            if refusal := _refusal(url, source=source, author=author_of(raw), overlay=overlay, login=login):
                _say_untaken(url, head, refusal)
                return None
            return _take(url, overlay=overlay, source=source)
    except (TransitionNotAllowed, ExpansionRefusedError) as refused:
        _say_untaken(url, head, str(refused))
        return None


def _refresh_source(ticket: Ticket, source: MergeRequestSource) -> None:
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if (locked.extra or {}).get("mr_source") == source.record():
            return
        identity = project_repo_identity_for_ticket(locked)
        if any(
            identity.canonical(repo).casefold() == source.repo.casefold()
            and branch_for_repository(locked.extra or {}, repo) == source.branch
            for repo in locked.repos or ()
        ):
            locked.merge_extra(set_keys={"mr_source": source.record()})


def _refusal(url: str, *, source: MergeRequestSource, author: str, overlay: str, login: str) -> str:
    if not author.strip():
        return "its author is unreadable"
    if (
        wrote := MergeRequestAuthor.who_wrote(url, author, overlay=overlay, login=login)
    ) is not MergeRequestAuthor.OWNER:
        return f"{author} wrote it, not the owner, so it is not taken as ours ({wrote})"
    return source.refusal or _out_of_scope(url, slug=source.repo, branch=source.branch, overlay=overlay)


def _out_of_scope(url: str, *, slug: str, branch: str, overlay: str) -> str:
    if not overlay:
        return "no overlay owns it"
    if not can_auto_create(AutoSource.OWN_MR) and not row_is_named(url):
        return "this instance opens no ticket for our own merge requests"
    repository = identity_from_host_and_slug(host_from_remote(url), slug)
    if not repository.host:
        return "its source forge is unreadable"
    on_branch = Ticket.objects.filter(pk__in=tickets_on_branch(branch, repository=repository)).exclude(issue_url=url)
    if numbers := sorted(on_branch.values_list("pk", flat=True)):
        return f"ticket {', '.join(map(str, numbers))} already works on {branch}"
    return ""


def _take(url: str, *, overlay: str, source: MergeRequestSource) -> Ticket:
    from teatree.core.intake.repo_expansion import expand_in_flight

    with transaction.atomic():
        ticket, _ = Ticket.objects.select_for_update().get_or_create(
            issue_url=url, defaults={"overlay": overlay, "role": Ticket.Role.AUTHOR}
        )
        ticket.take_as_our_merge_request(branch=source.branch)
        ticket.merge_extra(set_keys={"mr_source": source.record()})
        record_pr_url(ticket, url, source.branch)
        class_as_our_merge_request(ticket)
        expand_in_flight(ticket, [source.repo], reason="the branch of our own merge request", by=_TAKEN_BY)
    return ticket


def _say_untaken(url: str, head: str, reason: str) -> None:
    key = f"own-mr-take:{url}:{head}:{reason}"
    info_throttled(logger, key, "%s stays untaken at %s: %s", url, head[:8], reason, window_seconds=math.inf)
