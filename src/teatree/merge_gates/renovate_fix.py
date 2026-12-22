"""A Renovate merge request is reviewed and fixed on its login's listing; a finding is fixed on its own branch."""

import logging
import time
from collections.abc import Callable, Iterable

from teatree.approvals.authorizing_verdict import authorizing_verdict_at
from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.backends.gitlab.forge_users import is_bot_account
from teatree.core.asking.ladder import ask
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.merge.ticket_gates import merge_e2e_refusal
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.fix_round_decision import (
    asks_for_smaller_steps,
    generation_suffix,
    keep_fixing_option,
    round_bound,
    smaller_steps_option,
)
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard, counted, safe_card_title
from teatree.core.models import AutoReviewDispatch, DeferredQuestion, PullRequest, ReviewVerdict, Ticket
from teatree.core.models.finding_standard import is_blocking
from teatree.core.models.owner_card_subject import merge_request_subject
from teatree.core.models.ticket_start_record import StartSource, approve_start_once
from teatree.core.overlay_ownership import owns_forge_item
from teatree.core.review.forge_actors import is_renovate_mr
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, notes
from teatree.loop.own_mr_fix_rounds import kept_fixing
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_sweep_types import PrSummary
from teatree.merge_gates.followup_signal import followup_signal
from teatree.merge_gates.merge_e2e import e2e_at_merge
from teatree.merge_gates.merge_rework import rounds_before, schedule_merge_rework
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.source_activity.actors import username
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)

TICKET_FRAGMENT = "#renovate-fix"
CARD_PREFIX = "renovate-fix-bound:"
TITLE_FALLBACK = "A Renovate dependency update"
LISTING_DECISION = (
    "policy: the factory reviews and fixes every merge request of a login listed in renovate_author_logins"
)
GUIDANCE = (
    "This is a Renovate merge request: commit the fix on its own branch and push it there, never to a new merge "
    "request. Judge each note first and fix only what it rightly asks. After the push, resolve each note you fixed "
    "with the review command that resolves a discussion. Post no review note on it."
)
FIRST_FINDING_ONLY = "Fix only the first finding in this round and commit it on its own before touching the rest."


def open_renovates(
    host: CodeHostBackend,
    projects: Iterable[str],
    deadline: float | None,
    *,
    admits: Callable[[RawAPIDict], bool] | None = None,
) -> list[RawAPIDict]:
    """The open merge requests of *projects* that *admits* (Renovate's by default) and this instance owns."""
    found: list[RawAPIDict] = []
    for project in projects:
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning("Renovate listing: the scan budget is spent, so %s was not listed", project)
            break
        try:
            opened = host.list_prs(repo=project, state="open")
        except Exception:
            logger.exception("Renovate listing: the open merge requests of %s could not be listed", project)
            continue
        found += [pr for pr in opened if (is_renovate_mr(pr) if admits is None else admits(pr)) and owns_forge_item(pr)]
    return found


def open_bot_requests(host: CodeHostBackend, projects: Iterable[str], deadline: float | None) -> list[RawAPIDict]:
    """The open merge requests of *projects* a bot account opened, Renovate's among them."""
    return open_renovates(host, projects, deadline, admits=lambda pr: is_bot_account(pr.get("author")))


def renovate_round(
    pr: PrSummary, ref: PrRef, detail: RawAPIDict, merge_request: GitLabMergeRequest, failed_checks: Callable[[], str]
) -> ScanSignal | None:
    """The fix round this head needs, or its wait where no row may be opened for a Renovate merge request."""
    failure = failed_checks()
    if not can_auto_create(AutoSource.RENOVATE):
        policy = "no ticket is opened for a Renovate merge request on this instance"
        return followup_signal("waiting", pr.url, f"{policy}; {failure}" if failure else policy)
    if fixing := fix_round(pr, ref, detail, failed_checks=failure, discussions=merge_request.discussions()):
        return fixing
    ticket = resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id)
    reviewed = authorizing_verdict_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=pr.head_sha) is not None
    if ticket is None:
        unowned = (
            merge_e2e_refusal(None, ref, pr.head_sha, None)
            if reviewed
            else e2e_at_merge(merge_request, pr.head_sha, None).refusal
        )
        if unowned:
            ticket = started_fix_ticket(pr.url, ref.slug, detail)
    if ticket is not None and reviewed and (held := e2e_at_merge(merge_request, pr.head_sha, ticket).refusal):
        ticket.schedule_e2e_held_at_merge(pr.head_sha, reason=held)
        return followup_signal("waiting", pr.url, held)
    return None


def fix_round(
    pr: PrSummary, ref: PrRef, detail: RawAPIDict, *, failed_checks: str, discussions: list[RawAPIDict]
) -> ScanSignal | None:
    """The signal of the round this head needs, ``None`` when nothing blocks it."""
    url, head = pr.url, pr.head_sha
    if not (lines := _findings(ref, head, failed_checks, discussions)):
        return None
    ticket = started_fix_ticket(url, ref.slug, detail)
    kept = kept_fixing(CARD_PREFIX, url)
    listed = "; ".join(lines)
    since = kept.answered_at if kept else None
    if (earlier := rounds_before(ticket, head, since=since)) >= round_bound():
        title = str(detail.get("title") or "")
        _ask_at_the_bound(_card_marker(ticket, kept), pr, title, findings=len(lines), rounds=earlier)
        waits = f"{earlier} fix rounds did not clear it, so no more start until an admin answers the card"
        return followup_signal("renovate_fix_bound", url, f"{listed} ({waits})")
    guidance = f"{GUIDANCE} {FIRST_FINDING_ONLY}" if kept and asks_for_smaller_steps(kept.answer_text) else GUIDANCE
    rework = schedule_merge_rework(ticket, url=url, head=head, lines=lines, guidance=guidance)
    state = rework.detail or ("a fix round is queued" if rework.task else "a fix round is already queued")
    return followup_signal("renovate_fix", url, f"{listed} ({state})")


def apply_answer(row: DeferredQuestion) -> bool:
    return row.answered_by_an_admin


def _card_marker(ticket: Ticket, kept: DeferredQuestion | None) -> str:
    return f"{CARD_PREFIX}{ticket.pk}{generation_suffix(kept.pk if kept is not None else None)}"


def _ask_at_the_bound(marker: str, pr: PrSummary, title: str, *, findings: int, rounds: int) -> None:
    spent = counted(rounds, "fix round")
    ask(
        f"Should I keep fixing the Renovate merge request that still fails after {spent}?",
        marker=marker,
        card=QuestionCard(
            decision=AdminDecision.ARCHITECTURE,
            checked=(f"{pr.url} is held after {spent}.", f"{counted(findings, 'finding')} still hold it back."),
            blocker="Another round like the last ones would repeat work that did not clear the findings.",
            why="I start no more fix rounds on it until you decide.",
            options=(
                keep_fixing_option("I start another round with the full list of findings."),
                smaller_steps_option(
                    "I start another round that fixes only the first finding and commits it on its own."
                ),
            ),
            about=merge_request_subject(pr.url, safe_card_title(title, TITLE_FALLBACK)),
        ),
    )


def _findings(ref: PrRef, head: str, failed_checks: str, discussions: list[RawAPIDict]) -> list[str]:
    failed = [failed_checks] if failed_checks else []
    return [*failed, *_held_by_the_review(ref, head), *_unresolved_notes(discussions)]


def _held_by_the_review(ref: PrRef, head: str) -> list[str]:
    holds = ReviewVerdict.objects.unreconciled_holds_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head)
    blocking = [finding for hold in holds for finding in hold.structured_findings if is_blocking(finding)]
    if blocking:
        return [f"the cold review held {head[:8]} on {f.location()}: {f.summary}" for f in blocking]
    return [f"the cold review held {head[:8]} with no finding it could name"] if holds else []


def _unresolved_notes(discussions: list[RawAPIDict]) -> list[str]:
    lines = []
    for discussion in discussions:
        if opened := [note for note in notes([discussion]) if note.get("resolvable") and not note.get("resolved")]:
            note = opened[0]
            author, body = username(note.get("author")), str(note.get("body") or "").strip()
            lines.append(f"the unresolved note of discussion {discussion.get('id')} by {author}: {body}")
    return lines


def started_review_ticket(url: str, ref: PrRef, overlay: str) -> Ticket:
    ticket = AutoReviewDispatch.reviewer_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=url, overlay=overlay)
    approve_start_once(ticket, by=LISTING_DECISION, source=StartSource.RENOVATE_LISTING)
    return ticket


def started_fix_ticket(url: str, slug: str, detail: RawAPIDict) -> Ticket:
    branch, title = str(detail.get("source_branch") or ""), str(detail.get("title") or "")
    repos = [spec.name for spec in declared_repos().specs if spec.project_path == slug]
    ticket, _ = Ticket.objects.get_or_create(
        issue_url=f"{url}{TICKET_FRAGMENT}",
        defaults={
            "role": Ticket.Role.AUTHOR,
            "overlay": lambda: Ticket.creation_overlay(FACTORY_OVERLAY),
            "repos": repos,
            "extra": {"branch": branch, "pr_url_by_branch": {branch: url}, "description": title},
        },
    )
    PullRequest.objects.record_opened(ticket=ticket, url=url)
    approve_start_once(ticket, by=LISTING_DECISION, source=StartSource.RENOVATE_LISTING)
    return ticket
