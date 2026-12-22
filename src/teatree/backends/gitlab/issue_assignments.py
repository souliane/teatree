"""Each factory-assigned issue of the listing reconciled into its ticket: created, or refreshed from the issue."""

from typing import TYPE_CHECKING

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.backends.gitlab.assignment_board import Assignment, AssignmentBoard
from teatree.core.intake.board_revision import ISSUE_DETAIL_REVISION, confirms_issue_detail, snapshot_ticket_fields
from teatree.core.intake.label_admission import LabelPolicy
from teatree.core.intake.queue_order import BOARD_POSITION, DUE_DATE_UNREAD
from teatree.core.intake.ticket_kind_classification import classify_ticket_kind
from teatree.core.modelkit.due_date import DUE_DATE_REVISION
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.models import Ticket
from teatree.types import RawAPIDict, SyncResult

if TYPE_CHECKING:
    from teatree.backends.gitlab.assignment_board import AssignmentSnapshot
    from teatree.core.models.types import TicketExtra, TicketSiblingFields


def reconcile_positions(
    board: AssignmentBoard, snapshot: "AssignmentSnapshot", policy: LabelPolicy, result: SyncResult
) -> None:
    tickets = board.scope.tickets()
    retained: set[int] = set()
    for key, assignment in snapshot.assignments.items():
        existing = tickets.filter(repo_namespaced_key__iexact=key).first()
        if existing is None and Ticket.objects.filter(repo_namespaced_key__iexact=key).exists():
            continue
        if existing is not None and not board.includes(existing.issue_url):
            continue
        result.issues_found += 1
        if existing is not None:
            if _refresh_assignment(existing, assignment, snapshot.revision):
                result.tickets_updated += 1
            ticket_pk = existing.pk
        else:
            ticket_pk = _create_assignment(assignment, policy, board.scope.overlay, result)
        if ticket_pk is not None:
            retained.add(ticket_pk)
    for ticket in tickets.filter(extra__has_key=BOARD_POSITION).exclude(pk__in=retained).iterator():
        if board.includes(ticket.issue_url):
            ticket.merge_extra(pop_keys=[BOARD_POSITION])
            result.tickets_updated += 1


def _assignment_requester(issue: RawAPIDict) -> str:
    author = issue.get("author")
    author_handle = author.get("username") if isinstance(author, dict) else None
    return f"gitlab:{author_handle}" if isinstance(author_handle, str) and author_handle else ""


def _refresh_assignment(ticket: Ticket, assignment: Assignment, revision: int) -> bool:
    requester = _assignment_requester(assignment.issue)
    requester_updated = ticket.record_requester(requester) if requester else False
    fields = snapshot_ticket_fields(ticket, assignment.fields, revision)
    issue_updated = refresh_issue(
        ticket, assignment.issue, fields, confirms_presence=confirms_issue_detail(ticket, revision)
    )
    return bool(requester_updated or issue_updated)


def _create_assignment(
    assignment: Assignment, policy: LabelPolicy, overlay_name: str, result: SyncResult
) -> int | None:
    issue = assignment.issue

    raw_labels = issue.get("labels")
    labels = [str(label) for label in raw_labels] if isinstance(raw_labels, list) else []
    if not policy.admits(labels):
        return None

    if not can_auto_create(AutoSource.FOLLOWUP_SYNC):
        result.tickets_would_create += 1
        return None

    issue_title = str(issue.get("title", ""))
    ticket = Ticket.objects.create(
        issue_url=assignment.url,
        extra={"issue_title": issue_title, **assignment.fields},
        state=Ticket.State.NOT_STARTED,
        overlay=overlay_name,
        kind=classify_ticket_kind(labels=labels, title=issue_title),
    )
    get_resolver(RULE_DECIDED)("ticket_kind", ticket, labels)
    if requester := _assignment_requester(issue):
        ticket.record_requester(requester)
    result.tickets_created += 1
    return ticket.pk


def refresh_issue(
    ticket: Ticket,
    issue: RawAPIDict,
    fields: "TicketExtra",
    *,
    confirms_presence: bool,
    variant: str = "",
) -> bool:
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    fields = fields.copy()
    title = str(issue.get("title", ""))
    if title:
        fields["issue_title"] = title
    also_set: TicketSiblingFields = {}
    if seed := ticket.short_description_seed(title):
        also_set["short_description"] = seed
    if variant and ticket.variant != variant:
        also_set["variant"] = variant
    pop_keys = [key for key in ("tracker_404", DUE_DATE_UNREAD) if key in extra] if confirms_presence else None
    changed = bool(also_set or pop_keys) or any(
        extra.get(key) != value
        for key, value in fields.items()
        if key not in {DUE_DATE_REVISION, ISSUE_DETAIL_REVISION}
    )
    if changed or ISSUE_DETAIL_REVISION in fields:
        ticket.merge_extra(set_keys=fields, pop_keys=pop_keys, also_set=also_set or None)
    return changed
