"""Reconcile manually-opened MRs into ``PullRequest`` rows on each tick.

A PR opened OUTSIDE the ship pipeline — a manual ``glab mr create``, an MR opened
in another overlay — has no :class:`~teatree.core.models.pull_request.PullRequest`
row, so it never enters review-request tracking or the FSM. The loop's
:class:`~teatree.loop.scanners.my_prs.MyPrsScanner` already surfaces every open PR
each tick; this consolidator projects those ``my_pr.*`` signals into rows for the
PRs that resolve to a ticket — reusing the close-keyword footer parse and
``Ticket.extra["prs"]`` fallbacks the statusline index
(:mod:`teatree.loop.pr_ticket_index`) already uses.

A PR that resolves no ticket and that the owner wrote is taken as the
factory's own work (:mod:`teatree.loop.own_mr_adoption`); anyone else's stays
statusline-only (``PullRequest.ticket`` is non-null by design). New rows enter ``open``;
a live-merged PR transitions via ``mark_merged``. Rows are indistinguishable from
ship-pipeline rows, so review-request tracking and the FSM need no special-casing.
The tick runs it before it acts, so a fix round lands on the ticket the PR resolves to.

This mirrors :mod:`teatree.loop.open_prs`: the tick is the single fetch point and
the reconciler reuses the scan data it already produced — zero extra code-host
calls. A persisted row is written by ``PullRequest.objects.record_opened``, stamped
``CONFIRMED``: the ``my_pr.*`` scan that produced it is a live-forge read, so the row's
existence is re-read-confirmed by construction.
"""

import logging
import re
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.intake.forge_payload import head_sha
from teatree.core.intake.mr_source import MergeRequestSource, already_merged
from teatree.core.intake.repo_scope import identity_from_host_and_slug
from teatree.core.models import PullRequest, Ticket
from teatree.core.work_lease import WorkIdentity, register_work_claim, release_work_claim
from teatree.core.worktree.branch_owner import ticket_owning_pr_branch
from teatree.loop.open_prs import OPEN_PR_SIGNAL_KINDS
from teatree.loop.own_mr_adoption import take_our_merge_request
from teatree.loop.pr_ticket_index import _description_from_payload, resolve_author_ticket
from teatree.types import RawAPIDict
from teatree.utils.close_keywords import parse_closes_ticket
from teatree.utils.git_remote import host_from_remote
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.loop.scanners.base import ScanSignal

logger = logging.getLogger(__name__)

#: Work-lease owner for a PR opened outside the lifecycle. One identity
#: for the whole class: the lease answers "is someone already on this branch/PR?",
#: and the raw actor — a hand-run ``glab mr create``, an ad-hoc sub-agent worktree —
#: leaves no session id the loop could key on.
_MANUAL_PR_OWNER = "raw-pr-work"

_ISSUE_LINK_RE = re.compile(r"https?://[^\s()<>]+?/(?:-/)?(?:issues|work_items)/\d+")


@dataclass(frozen=True, slots=True)
class _ScannedPr:
    url: str
    iid: int
    slug: str
    description: str
    merged: bool
    source: MergeRequestSource | None
    raw: RawAPIDict
    login: str
    head: str = ""
    title: str = ""


def _scanned_prs(signals: "list[ScanSignal]") -> list[_ScannedPr]:
    """Project the tick's ``my_pr.*`` signals into reconciliation inputs, deduped by URL."""
    seen: set[str] = set()
    prs: list[_ScannedPr] = []
    for signal in signals:
        if signal.kind not in OPEN_PR_SIGNAL_KINDS:
            continue
        payload = signal.payload
        url = payload.get("url")
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        ref = pr_ref_from_url(url)
        raw = payload.get("raw")
        raw_dict: RawAPIDict = raw if isinstance(raw, dict) else {}
        iid = payload.get("iid")
        head = str(payload.get("head_sha") or head_sha(raw_dict))
        prs.append(
            _ScannedPr(
                url=url,
                iid=iid if isinstance(iid, int) and iid > 0 else (ref.pr_id if ref else 0),
                slug=ref.slug if ref else "",
                description=_description_from_payload(payload),
                merged=already_merged(raw_dict),
                source=MergeRequestSource.from_listing(ref, raw_dict, head) if ref else None,
                raw=raw_dict,
                login=str(payload.get("forge_login") or ""),
                head=head,
                title=str(payload.get("title") or raw_dict.get("title") or ""),
            )
        )
    return prs


def _resolve_ticket(pr: _ScannedPr) -> Ticket | None:
    """Resolve the ticket a scanned PR belongs to, or ``None`` (one with no footer, owner or link stays unbound).

    Footer first: a ``Closes/Fixes #N`` keyword parsed from the PR body resolves
    against the collision-free ``<slug>#N`` repo-namespaced key so issue #N of one
    repo never binds a PR from another. Falls back to the FK + ``Ticket.extra["prs"]``
    walk :func:`resolve_author_ticket` already implements for a bare manual MR, then to the head branch's live ticket.
    """
    number = parse_closes_ticket(pr.description)
    if number and pr.slug:
        with suppress(Ticket.DoesNotExist):
            return Ticket.objects.resolve(f"{pr.slug}#{number}")
    ticket = resolve_author_ticket(slug=pr.slug, pr_id=pr.iid, pr_url=pr.url)
    source = pr.source
    return (
        ticket
        or (
            ticket_owning_pr_branch(
                source.branch, repository=identity_from_host_and_slug(host_from_remote(pr.url), source.repo)
            )
            if source and not source.refusal
            else None
        )
        or _linked_issue_ticket(pr)
    )


def _linked_issue_ticket(pr: _ScannedPr) -> Ticket | None:
    """The one live ticket whose issue the title or description links; a link to several or to none binds nothing.

    Factory merge requests link their work item rather than close it (the push refuses a closing keyword), so the
    footer alone never binds them.
    """
    links = {match.group(0) for match in _ISSUE_LINK_RE.finditer(f"{pr.title}\n{pr.description}")}
    live = {
        ticket.pk: ticket
        for link in links
        for ticket in Ticket.objects.matching_issue(link)
        .exclude(role=Ticket.Role.REVIEWER)
        .exclude(state__in=Ticket.finished_states())
    }
    return next(iter(live.values())) if len(live) == 1 else None


def _work_identity(row: PullRequest) -> WorkIdentity:
    return WorkIdentity(repo=row.repo, pr_url=row.url, issue_url=row.ticket.issue_url)


def _reconcile_one(pr: _ScannedPr) -> bool:
    """Upsert one row; return True when a row was created or transitioned to merged."""
    row = PullRequest.objects.recorded_row(pr.url)
    changed = False
    if row is None:
        if ticket := _resolve_ticket(pr):
            row = PullRequest.objects.record_opened(ticket=ticket, url=pr.url)
        elif take_our_merge_request(pr.url, raw=pr.raw, head=pr.head, login=pr.login):
            row = PullRequest.objects.get(url=pr.url)
        if row is None:
            return False
        changed = True
    elif row.ticket.issue_url == pr.url and not pr.merged:
        was_review = row.ticket.role == Ticket.Role.REVIEWER
        owner = take_our_merge_request(pr.url, raw=pr.raw, head=pr.head, login=pr.login)
        changed = was_review and owner is not None
    if pr.merged and PullRequest.objects.settle_forge_state(row, "merged"):
        changed = True
        release_work_claim(_work_identity(row), owner=_MANUAL_PR_OWNER)
    elif not pr.merged:
        # A PR opened outside the lifecycle IS active branch/PR work:
        # registering it here is what makes the interactive session and the loop
        # mutually visible, so the loop defers instead of racing the branch.
        register_work_claim(_work_identity(row), owner=_MANUAL_PR_OWNER)
    return changed


def reconcile_manual_prs(signals: "list[ScanSignal]") -> int:
    """Upsert a ``PullRequest`` row per open-PR signal that resolves to a ticket.

    Returns the number of rows created or transitioned to merged. Idempotent —
    re-running over the same signals changes nothing (rows are unique on URL).
    Per-row isolation: a single bad row is logged and skipped so it can never
    abort the reconciliation of the others.
    """
    count = 0
    for pr in _scanned_prs(signals):
        try:
            if _reconcile_one(pr):
                count += 1
        except Exception:
            logger.exception("manual-PR reconcile failed for %s — skipping", pr.url)
    return count
