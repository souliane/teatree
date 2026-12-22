"""A start with no start card: an issue assigned to the factory alone, labelled by an admin, or assigned to admins.

In ``personal`` the factory's identity is the person's own login, so an assignment alone is never a yes there: whoever
made it, the ticket asks its start card in the person's private chat first. A person who orders the start from the
signed-in dashboard is the yes, recorded under the assignment (:func:`ordered_start_approval`).

The standing yes counts only when an admin operator, not the factory's own account, last added the label; anything
else, an unreadable label history included, leaves the ticket to its start card. A ticket it starts is approved in
the start ledger, naming that admin and the label.

With ``standing_start_assigned`` on, an issue whose every assignee is an admin operator, assigned by a registered
operator, starts in either mode once its check before asking finds nothing against it; one another person also holds,
one whose assignment history cannot be read, or one the check finds finished or held, asks its card.
"""

import datetime as dt
import logging

from django.utils import timezone

from teatree.core.intake.factory_admission import assigned_alone_to, assignee_handles
from teatree.core.intake.label_admission import payload_labels
from teatree.core.intake.standing_start import standing_start_assigned, standing_start_label
from teatree.core.models import Ticket
from teatree.core.models.ticket_start_record import StartSource, approve_start_once, never_start, start_approval
from teatree.deployment_mode import holds
from teatree.label_match import normalize_labels
from teatree.ops.models.operator import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.source_activity.actors import ForgeActors
from teatree.ticket_intake.factory_presence import factory_identities, issue_key
from teatree.ticket_intake.intake_requester import (
    LabelHistoryUnreadableError,
    assignment_applier,
    label_applier,
    read_issue,
)
from teatree.types import AskerLevel, RawAPIDict

logger = logging.getLogger(__name__)

ASSIGNED_TO_THE_FACTORY = "assigned the issue to the factory identity alone"
READ_AT_KEY = "standing_yes_read_at"
ASSIGNMENT_READ_AT_KEY = "standing_yes_assignment_read_at"
ASSIGNMENT_SEEN_KEY = "standing_yes_assignment_seen"
APPLIER_KEY = "standing_yes_admin_applier"
REREAD_AFTER = dt.timedelta(hours=1)


def _label_on(issue: RawAPIDict) -> str:
    wanted = normalize_labels((standing_start_label(FACTORY_OVERLAY),))
    return next((name for name in payload_labels(issue) if wanted and normalize_labels((name,)) == wanted), "")


def admin_applier(issue: RawAPIDict, url: str) -> str:
    """The admin who last added the standing start label to *issue*; empty when nobody the standing yes covers did."""
    if not (label := _label_on(issue)):
        return ""
    if isinstance(carried := issue.get(APPLIER_KEY), str):
        return carried
    try:
        applier = label_applier(issue, url, label)
    except LabelHistoryUnreadableError as unread:
        logger.warning("who added %s to %s is unknown, so its start card is asked: %s", label, url, unread)
        return ""
    if applier.casefold() in ForgeActors.for_url(url).factory:
        return ""
    return applier if Operator.objects.level_of(gitlab_handle=applier) is AskerLevel.ADMIN else ""


def issue_before_start(url: str, *, approved: bool) -> RawAPIDict:
    """*url*'s issue, read before a start's transaction; with no admin's approval it carries the admin applier found."""
    try:
        issue = read_issue(url)
    except LabelHistoryUnreadableError as unread:
        logger.info("the issue %s was not read for the standing yes: %s", url, unread)
        return {}
    return issue if approved else {**issue, APPLIER_KEY: admin_applier(issue, url)}


def start_on_standing_yes(
    ticket: Ticket,
    issue: RawAPIDict | None = None,
    *,
    throttled: bool = False,
    checked: bool = False,
    dry_run: bool = False,
) -> bool:
    """Approve *ticket* on its issue's assignment or an admin's label; *throttled* reads the issue hourly.

    An admin's assignment counts with ``standing_start_assigned`` on: on *checked*, once the check before asking found
    nothing against the ticket, and on every read of a ticket it already started. *dry_run* says whether it would
    count once checked, approving nothing and reading the issue at most hourly.
    """
    if ticket.role != Ticket.Role.AUTHOR or never_start(ticket) is not None:
        return False
    assigned = standing_start_assigned(FACTORY_OVERLAY)
    if (checked or dry_run) and not assigned:
        return False
    if dry_run:
        return _assigned_by_an_admin(ticket, issue)
    if issue is None and (issue := _read(ticket, throttled=throttled)) is None:
        return False
    if checked:
        return _approved_by_admins_assignment(ticket, issue)
    started_on_it = assigned and _approval_source(ticket) == StartSource.STANDING_ASSIGNED
    return (
        _approved_by_label(ticket, issue)
        or _approved_by_assignment(ticket, issue)
        or (started_on_it and _approved_by_admins_assignment(ticket, issue))
    )


def _assigned_by_an_admin(ticket: Ticket, issue: RawAPIDict | None) -> bool:
    """Whether an admin assigned the issue to admins alone; read at most hourly, the last answer standing between.

    A check before asking that answers on a later pass then finds the same answer the pass that started it read, so
    the ticket starts instead of being asked about.
    """
    if issue is None and _read_within_the_hour(ticket, ASSIGNMENT_READ_AT_KEY):
        return (ticket.extra or {}).get(ASSIGNMENT_SEEN_KEY) is True
    if issue is None and (issue := _read(ticket, throttled=True, stamp=ASSIGNMENT_READ_AT_KEY)) is None:
        ticket.merge_extra(set_keys={ASSIGNMENT_SEEN_KEY: False})
        return False
    seen = bool(_admins_assigner(ticket, issue))
    ticket.merge_extra(set_keys={ASSIGNMENT_SEEN_KEY: seen})
    return seen


def _approval_source(ticket: Ticket) -> str:
    return str((start_approval(ticket) or {}).get("source", ""))


def _admins_assigner(ticket: Ticket, issue: RawAPIDict) -> str:
    """The operator who assigned the issue to admins alone, read from its history; empty on any doubt."""
    admins = frozenset(
        handle
        for handle in assignee_handles(issue)
        if Operator.objects.level_of(gitlab_handle=handle) is AskerLevel.ADMIN
    )
    return _assigning_operator(issue, ticket.issue_url, admins) if admins else ""


def _approved_by_admins_assignment(ticket: Ticket, issue: RawAPIDict) -> bool:
    if not (applier := _admins_assigner(ticket, issue)):
        return False
    admins = ", ".join(sorted(handle for handle in assignee_handles(issue)))
    ticket.record_assigner(applier)
    approve_start_once(
        ticket,
        by=f"gitlab:{applier} assigned {admins}; standing yes for issues assigned to admins alone",
        source=StartSource.STANDING_ASSIGNED,
    )
    return start_approval(ticket) is not None


def _assigning_operator(issue: RawAPIDict, url: str, identities: frozenset[str]) -> str:
    """The operator who assigned *url* to *identities* alone; empty on any doubt."""
    if not assigned_alone_to(issue, identities):
        return ""
    try:
        applier = assignment_applier(issue, url, identities)
    except LabelHistoryUnreadableError as unread:
        logger.warning("who assigned %s is unknown, so its start card is asked: %s", url, unread)
        return ""
    return "" if Operator.objects.level_of(gitlab_handle=applier) is AskerLevel.UNKNOWN else applier


def _assignment_words(applier: str) -> str:
    return f"gitlab:{applier} {ASSIGNED_TO_THE_FACTORY}"


def ordered_start_approval(url: str, issue: RawAPIDict) -> tuple[str, StartSource] | None:
    """Who approves a start a person orders without naming one, in ``personal``, where an assignment asks its card."""
    if (
        holds("start_card", when_absent=True)
        or admin_applier(issue, url)
        or not (applier := _assigning_operator(issue, url, factory_identities(url)))
    ):
        return None
    return _assignment_words(applier), StartSource.ASSIGNMENT


def _approved_by_assignment(ticket: Ticket, issue: RawAPIDict) -> bool:
    """Assignment is honoured in ``company`` when an operator made it; any doubt leaves the ticket to its start card."""
    # An approved ticket still reads as covered: the ended-wait pass asks this before it resumes one.
    if start_approval(ticket) is None and holds("start_card"):
        return False
    if not (applier := _assigning_operator(issue, ticket.issue_url, factory_identities(ticket.issue_url))):
        return False
    ticket.record_assigner(applier)
    approve_start_once(ticket, by=_assignment_words(applier), source=StartSource.ASSIGNMENT)
    return True


def _approved_by_label(ticket: Ticket, issue: RawAPIDict) -> bool:
    label = standing_start_label(FACTORY_OVERLAY)
    if not label:
        return False
    if start_approval(ticket) is not None:
        return bool(_label_on(issue))
    if not (applier := admin_applier(issue, ticket.issue_url)):
        return False
    approve_start_once(
        ticket,
        by=f"gitlab:{applier} applied {label}; standing yes",
        source=StartSource.STANDING_YES,
    )
    return True


def _read_within_the_hour(ticket: Ticket, stamp: str) -> bool:
    last = (ticket.extra or {}).get(stamp)
    return isinstance(last, str) and timezone.now() - dt.datetime.fromisoformat(last) < REREAD_AFTER


def _read(ticket: Ticket, *, throttled: bool, stamp: str = READ_AT_KEY) -> RawAPIDict | None:
    if issue_key(ticket.issue_url) is None:
        return None
    if throttled and _read_within_the_hour(ticket, stamp):
        return None
    if throttled:
        ticket.merge_extra(set_keys={stamp: timezone.now().isoformat()})
    try:
        return read_issue(ticket.issue_url)
    except LabelHistoryUnreadableError as unread:
        logger.info("the issue of ticket %s was not read for the standing yes: %s", ticket.pk, unread)
        return None
