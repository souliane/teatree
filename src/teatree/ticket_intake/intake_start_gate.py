"""Starting an issue at an admin's word: the answered start cards, the owner's skips, and the one ``start_issue``."""

import datetime as dt
import hashlib
import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core.answering.card_order import Carrier, coordinator_carrier, settle_as_order
from teatree.core.intake.issue_not_planned import close_issue_not_planned
from teatree.core.intake.smoke_repository import bind_smoke_repository
from teatree.core.intake.start_card_options import read_again_next_pass
from teatree.core.intake.ticket_start_approval import NOT_NOW_KEY, Verb, continue_in_the_card_thread
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import ImplementedIssueMarker, Ticket
from teatree.core.models.acting_admin import acting_admin_for, record_acting_admin
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_card_subject import issue_subject
from teatree.core.models.ticket_start_record import StartSource
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlay_repos import owned_repo_slugs
from teatree.core.worktree.dev_repo import issue_url_slug
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_link
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence import persist_agent_actions
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.standing_start import issue_before_start, ordered_start_approval
from teatree.ticket_intake.start_proposal import PROPOSAL_KEY, Proposal
from teatree.types import AdminCardKind
from teatree.utils.url_slug import issue_url_forms, pr_ref_from_url

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models import Task
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

START_PREFIX = AdminCardKind.START.value
SKIPPED_AT_KEY = "start_skipped_at"
SKIP_MARKER_KEY = "start_skip_marker"
REQUEUED_AT_KEY = "start_requeued_at"
STARTED_AT_KEY = "start_started_at"
REFINE_PENDING_KEY = "refine_pending"
STARTED_BY_OWNER = "started by the owner"
_DIGEST_CHARS = 24
_WHY = "You decide what starts."
_WHY_REFINED = "Refinement is not automated yet, so the choice is yes, not now, never or on hold."


@dataclass(frozen=True, slots=True)
class SkippedStart:
    url: str
    title: str
    requester: str
    skipped_at: dt.datetime
    question_id: int
    prechecks: tuple[str, ...]


def apply_answers() -> int:
    """Act on an admin's answers: yes begins the work, never or on hold keeps it out, refine opens a coordinator.

    Words no option reads, by themselves or by a model, go to the coordinator.
    """
    pending = _start_rows().filter(answered_at__isnull=False, applied_at__isnull=True).order_by("answered_at")
    applied = 0
    for row in pending:
        try:
            applied += row.answered_by_an_admin and _apply(row)
        except Exception:
            logger.exception("the answer to start question %s was not applied", row.pk)
    return applied


def apply_answer_row(row: DeferredQuestion) -> bool:
    """Act on one owner answer to a start question, outside any write transaction; ``False`` when none was due."""
    return row.answered_by_an_admin and _apply(row)


def skipped_start_proposals() -> list[SkippedStart]:
    """The issues the owner skipped, newest first; one queued again or started is not listed until skipped again."""
    skipped: list[SkippedStart] = []
    for row in _start_rows().filter(answered_at__isnull=False):
        proposal = Proposal.from_row(row)
        if proposal is not None and _is_skipped(row):
            skipped.append(
                SkippedStart(
                    proposal.url,
                    proposal.title,
                    proposal.requester,
                    dt.datetime.fromisoformat(row.evidence[SKIPPED_AT_KEY]),
                    row.pk,
                    proposal.prechecks,
                )
            )
    return sorted(skipped, key=lambda item: item.skipped_at, reverse=True)


class StartNotCreatedError(RuntimeError):
    """The start was ordered but no ticket or planning task came of it, so nothing is kept."""


class StartRefusedError(RuntimeError):
    """The issue cannot be started now, and nothing was changed."""


def requeue_skipped_start(issue_url: str) -> bool:
    """Lift the skip so intake asks again; only the marker the skip wrote is lifted, never another one."""
    with transaction.atomic():
        row = _lift_skip(issue_url)
        if row is None:
            return False
        row.evidence[REQUEUED_AT_KEY] = timezone.now().isoformat()
        row.save(update_fields=["evidence"])
        return True


def start_issue(
    issue_url: str,
    *,
    requested_by: str = "",
    approved_by: str = "",
    source: StartSource = StartSource.CARD,
    issue: "RawAPIDict | None" = None,
) -> "Task":
    """Start *issue_url* at the word of *approved_by*, recorded as *source*: its ticket and planning, no slot check.

    Without an approver the start gate refuses the planning, so nothing is kept and ``StartNotCreatedError`` says so.
    The owner's skip, when there is one, is lifted and the row reads as started. An issue that already has a ticket,
    or lies outside the scanned repos, is refused. Without *issue* the issue is read here, so a caller inside a
    transaction passes the one it already holds.
    """
    forms = issue_url_forms(issue_url)
    canonical = forms[0]
    if issue is None:
        issue = issue_before_start(canonical, approved=bool(approved_by))
    with transaction.atomic():
        if ticket := Ticket.objects.filter(issue_url__in=forms).first():
            msg = f"ticket #{ticket.pk} ({ticket.state}) already owns it"
            raise StartRefusedError(msg)
        if (row := next(filter(None, map(_lift_skip, forms)), None)) is not None:
            row.evidence[STARTED_AT_KEY] = timezone.now().isoformat()
            row.save(update_fields=["evidence"])
        elif refusal := _scan_refusal(issue_url):
            raise StartRefusedError(refusal)
        errors: dict[str, str] = {}
        action = DispatchAction(
            kind="agent",
            zone="t3:orchestrator",
            detail=f"start the issue {canonical}",
            payload={
                "url": canonical,
                "overlay": FACTORY_OVERLAY,
                "auto_start": True,
                "issue": issue,
                **({"requested_by": requested_by} if requested_by else {}),
                **({"start_approved_by": approved_by, "start_approval_source": str(source)} if approved_by else {}),
            },
        )
        created = persist_agent_actions([action], errors=errors)
        if not created:
            raise StartNotCreatedError(errors.get("persist:t3:orchestrator") or "no planning task was scheduled")
        if source == StartSource.SMOKE_RUN and not bind_smoke_repository(created[0].ticket):
            msg = "the smoke issue must be in the declared factory repository"
            raise StartNotCreatedError(msg)
        for pending in (row for form in forms for row in _rows_for(form) if row.is_pending):
            pending.mark_stale(STARTED_BY_OWNER, resolver_id="intake_start")
        return created[0]


def start_ordered_issue(issue_url: str) -> "Task":
    """A start a person orders without naming an approver: an operator's assignment approves it, as the order's."""
    canonical = issue_url_forms(issue_url)[0]
    issue = issue_before_start(canonical, approved=False)
    approved_by, source = ordered_start_approval(canonical, issue) or ("", StartSource.CARD)
    return start_issue(issue_url, approved_by=approved_by, source=source, issue=issue)


def _admitted_repo_slugs() -> tuple[str, ...]:
    return owned_repo_slugs(get_overlay(FACTORY_OVERLAY))


def _scan_refusal(url: str) -> str:
    """Why *url* is not an issue of a repo intake scans, or ``""`` when it is one."""
    try:
        trusted_forge_link(url)
    except UntrustedForgeHostError as untrusted:
        return f"not a link on the forge intake scans: {untrusted.reason}"
    slug = issue_url_slug(url).casefold()
    if pr_ref_from_url(url) is not None or slug not in {admitted.casefold() for admitted in _admitted_repo_slugs()}:
        return "not an issue of a repo intake scans"
    return ""


def _lift_skip(issue_url: str) -> DeferredQuestion | None:
    """The locked skipped row once the marker its skip wrote is lifted; None, and nothing changed, otherwise."""
    locked = _rows_for(issue_url).select_for_update()  # select-for-update: caller-atomic
    row = next((row for row in locked if _is_skipped(row)), None)
    if row is None:
        return None
    lifted = ImplementedIssueMarker.objects.filter(
        pk=row.evidence[SKIP_MARKER_KEY],
        issue_url=issue_url,
        overlay=FACTORY_OVERLAY,
        state=ImplementedIssueMarker.State.DECLINED,
        ticket__isnull=True,
    ).update(state=ImplementedIssueMarker.State.ABANDONED)
    return row if lifted else None


def _start_rows() -> "QuerySet[DeferredQuestion]":
    return DeferredQuestion.objects.filter(dedupe_marker__startswith=START_PREFIX).order_by("-pk")


def _digest(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:_DIGEST_CHARS]


def _marker(url: str, generation: int) -> str:
    return f"{START_PREFIX}{_digest(url)}:{generation}"


def _rows_for(url: str) -> "QuerySet[DeferredQuestion]":
    return _start_rows().filter(dedupe_marker__startswith=f"{START_PREFIX}{_digest(url)}:")


def _is_skipped(row: DeferredQuestion) -> bool:
    """Skipped by the owner's answer with a marker of its own, and neither queued again nor started since."""
    evidence = row.evidence
    lifted = REQUEUED_AT_KEY in evidence or STARTED_AT_KEY in evidence
    return SKIPPED_AT_KEY in evidence and evidence.get(SKIP_MARKER_KEY) is not None and not lifted


def _record_card(proposal: Proposal, *, generation: int, refined: bool = False) -> DeferredQuestion:
    question = "Start this work?"
    card = QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=tuple(one_sentence(line) for line in proposal.prechecks),
        blocker="Only the owner decides which ticket the factory starts.",
        why=_WHY_REFINED if refined else _WHY,
        options=Verb.options(stale=proposal.stale),
        about=issue_subject(proposal.url, proposal.title),
    ).with_quote(question, _quote(proposal, refined=refined))
    with transaction.atomic():
        row = DeferredQuestion.record(question, dedupe_marker=_marker(proposal.url, generation), card=card)
        if PROPOSAL_KEY not in row.evidence:
            row.evidence |= {PROPOSAL_KEY: asdict(proposal)}
            row.save(update_fields=["evidence"])
    return row


def _quote(proposal: Proposal, *, refined: bool) -> str:
    parts = [_WHY_REFINED] if refined else []
    parts.append(proposal.summary or "The description is empty.")
    if proposal.requester:
        parts.append(f"Asked by {proposal.requester}.")
    parts += [proposal.prechecks[0], *proposal.notes, "Linked merge requests and parent not checked."]
    return " ".join(one_sentence(part) for part in parts)


@read_again_next_pass
def _apply(row: DeferredQuestion) -> bool:
    if row.applied_at is not None or (found := Proposal.from_row(row)) is None:
        return False
    if (verb := Verb.read(row)) is None:
        return bool(settle_as_order(row, _coordinator(row, found)))
    with transaction.atomic():
        locked = DeferredQuestion.objects.select_for_update().get(pk=row.pk)
        proposal = Proposal.from_row(locked)
        if locked.applied_at is not None or proposal is None:
            return False
        refining = _act(locked, proposal, verb)
        if refining is None:
            _settle(locked)
    if refining is not None:
        _refine(locked, refining)
        _settle(locked)
    return True


def _act(row: DeferredQuestion, proposal: Proposal, verb: Verb) -> Proposal | None:
    """Apply *verb* on the locked *row*; the proposal to refine once the lock is released, else ``None``."""
    if verb is Verb.YES:
        _start_now(proposal, row)
    elif verb in {Verb.NEVER, Verb.ON_HOLD}:
        row.evidence |= {SKIPPED_AT_KEY: timezone.now().isoformat(), SKIP_MARKER_KEY: _skip(proposal)}
        if verb is Verb.NEVER:
            transaction.on_commit(lambda: close_issue_not_planned(proposal.url, overlay=FACTORY_OVERLAY), robust=True)
    elif verb is Verb.NOT_NOW:
        row.evidence |= {NOT_NOW_KEY: timezone.now().isoformat()}
    elif verb is Verb.REFINE and (newest := _rows_for(proposal.url).first()) is not None and newest.pk == row.pk:
        return proposal
    return None


def _coordinator(row: DeferredQuestion, proposal: Proposal) -> Carrier:
    options = "; ".join(option.label for option in Verb.shown(row))
    return coordinator_carrier(
        overlay=FACTORY_OVERLAY,
        ticket_id=None,
        key="intake-answer",
        summary=f"Settle the start proposal {proposal.url} as the admin's words on question #{row.pk} say",
        brief=(
            f"The admin answered start question #{row.pk} about {proposal.url} with the message above. It reads as "
            f"none of the card's options ({options}), so nothing was applied and no card asks again. Carry out what "
            "the words decide, as that admin: `ticket_start` with the issue link starts it. When the words decide "
            "nothing, ask the admin."
        ),
    )


def _settle(row: DeferredQuestion) -> None:
    row.applied_at = timezone.now()
    row.save(update_fields=["evidence", "applied_at"])


def _start_now(proposal: Proposal, card: DeferredQuestion) -> None:
    """Begin the work the moment "start" is recorded, as the admin who said so; a refusal leaves it to the next tick."""
    try:
        with transaction.atomic():
            task = start_issue(
                proposal.url,
                requested_by=proposal.requester,
                approved_by=acting_admin_for(card) or "admin",
                source=StartSource.CARD,
                issue={"web_url": proposal.url, "labels": list(proposal.labels)},
            )
    except (StartRefusedError, StartNotCreatedError) as held:
        logger.info("start of %s is left to the next intake tick: %s", proposal.url, held)
        return
    record_acting_admin(card, task.ticket_id)
    continue_in_the_card_thread(card, task.ticket_id)


def _refine(row: DeferredQuestion, proposal: Proposal) -> None:
    """Hand the refine to a coordinator in the card thread; without one, ask the card again without refine.

    Run after the answer is settled, outside its transaction: the hand-over waits on the live session.
    """
    from teatree.ticket_intake import intake_refine_dispatch

    if REFINE_PENDING_KEY in row.evidence:
        return
    try:
        task = intake_refine_dispatch.open_refine_conversation(row, proposal)
    except Exception:
        logger.exception("no coordinator conversation was opened for start question %s", row.pk)
        task = None
    if task is None:
        _record_card(proposal, generation=_rows_for(proposal.url).count(), refined=True)
        return
    row.evidence |= {REFINE_PENDING_KEY: {"task": task.pk, "at": timezone.now().isoformat()}}
    row.save(update_fields=["evidence"])


def _skip(proposal: Proposal) -> int | None:
    """Keep the issue out of intake with a DECLINED marker that belongs to no ticket; its pk, or None when not ours."""
    given_up = Q(state=ImplementedIssueMarker.State.ABANDONED, ticket__isnull=True)
    marker = ImplementedIssueMarker.objects.decline(proposal.url, FACTORY_OVERLAY, only=given_up)
    return marker.pk if marker is not None else None
