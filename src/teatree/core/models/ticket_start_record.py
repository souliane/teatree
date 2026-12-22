"""The one start gate: no task on a ticket is created before an admin said yes to starting it.

Fail closed: no owner grant, ``autonomy`` setting, ``approval_dial`` or expedite satisfies it. The only exemptions are
the card-composing phase, a live admin direct message on the standing conversation, a reviewer or fix ticket on a merge
request whose author ticket an admin approved, a review of a merge request no factory ticket authors that is classed as
our own (the factory's or the owner's) or as a colleague's request, a loop's own schedule row, and a row on the internal
anchor that is positively known to be an admin's own (``starts_without_approval``); every other row waits for its card.
An approval records its source: the card, an admin's ``do`` at a terminal, an admin's Slack message to the coordinator,
an admin's standing yes on an issue an admin labelled ``standing_start_label``, an operator's assignment of the issue to
the factory identity alone, an admin's yes on a directive's ratify card, an admin's yes on a loop's standing schedule
row carried to the ticket of each run it opens, the factory's own repair of a fault it found (``SelfRepair``, never
carded: a self-improve ticket, one open at a time, or the row of an obligation its own loops raised, which the ask
ledger's dispatcher paces), an admin's
listing of a Renovate login in ``renovate_author_logins`` (the reviewer ticket of a merge request of that login, and the
ticket that fixes it), or the backfill at the gate's introduction (``core.0070``).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from django.utils import timezone
from django_fsm import can_proceed

from teatree.core.forge_url import is_cadence_anchor_url, umbrella_row
from teatree.core.modelkit.phases import CARD_SERVING_PHASES, CRITIC_PHASE, E2E_PHASE, normalize_phase
from teatree.core.modelkit.review_origin import classed_to_start_without_author
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.directive import INTERPRET_KIND, Directive
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.merge_clear import MergeClear
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.deployment_mode import OFF, SELF_IMPROVE_ACT_SETTING, switch_value
from teatree.types import START_TICKET_CARD, ts_seconds
from teatree.utils.url_slug import pr_ref_from_url


def _nobody(_key: int) -> bool:
    return False


@dataclass(frozen=True, slots=True)
class LoopRowKind:
    """Who made a row of one kind of loop row, read by its number: an admin's own words, or the factory's own loops."""

    made_by_an_admin: Callable[[int], bool]
    raised_by_the_factory: Callable[[int], bool] = _nobody
    recorded_by_an_agent: Callable[[int], bool] = _nobody


_LOOP_ROW_KINDS: dict[str, LoopRowKind] = {INTERPRET_KIND: LoopRowKind(Directive.objects.captured_by_an_admin)}
APPROVAL_KEY = "start_approval"
NEVER_KEY = "never_start"
LIVE_MESSAGE_SECONDS = 30 * 60
SELF_REPAIR_SOURCE = "self_improve"
SELF_REPAIR_APPROVER = "the factory"


class StartSource(StrEnum):
    CARD = "card"
    TERMINAL = "terminal"
    ADMIN_MESSAGE = "admin message: an admin's Slack message to the coordinator naming this ticket"
    STANDING_YES = "standing yes: an admin's standing yes for every issue carrying the standing_start_label"
    STANDING_ASSIGNED = (
        "standing yes: an admin's standing yes for every issue whose assignees are all admins, once its check before "
        "asking says to start it"
    )
    ASSIGNMENT = "assignment: an operator assigned the issue to the factory identity alone"
    RATIFY_CARD = "ratify card: an admin's yes on the directive's ratify card"
    RENOVATE_LISTING = (
        "renovate listing: an admin listed the login of the merge request's author in renovate_author_logins"
    )
    BACKFILL = "backfill at the introduction of the start gate: the factory had begun this ticket before it"
    SMOKE_RUN = "smoke run: a factory smoke run starts at once, with no start card and no intake slot"
    SELF_REPAIR = "self repair: the factory's own repair of a fault it or its loops found, started with no start card"
    OWN_CHECK = "own check: the factory's check before asking found a follow-up it recorded for itself not needed"


def is_live_message(slack_ts: str, *, read_at: float | None = None) -> bool:
    """A Slack message read while fresh (*read_at*, default now); one a catch-up replays later never starts work."""
    try:
        sent = ts_seconds(slack_ts, strict=True)
    except ValueError:
        return False
    return (time.time() if read_at is None else read_at) - sent <= LIVE_MESSAGE_SECONDS


def _record(ticket: Ticket, key: str) -> dict[str, str] | None:
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    row = extra.get(key)
    return row if isinstance(row, dict) and row.get("by") else None


def start_approval(ticket: Ticket) -> dict[str, str] | None:
    return _record(ticket, APPROVAL_KEY)


def never_start(ticket: Ticket) -> dict[str, str] | None:
    return _record(ticket, NEVER_KEY)


class StartHold:
    @staticmethod
    def covers(url: str) -> bool:
        """Whether the owner keeps the factory off the issue or merge request at *url*."""
        return any(never_start(ticket) for ticket in Ticket.objects.matching_issue(url))


def _stamp(by: str, source: StartSource) -> dict[str, str]:
    return {"by": by, "source": str(source), "at": timezone.now().isoformat()}


def approve_start(ticket: Ticket, *, by: str, source: StartSource) -> None:
    ticket.merge_extra(set_keys={APPROVAL_KEY: _stamp(by, source)}, pop_keys=[NEVER_KEY])


def approve_start_once(ticket: Ticket, *, by: str, source: StartSource, overriding_never: bool = False) -> bool:
    """Approve *ticket* once; an admin's ``do`` is a deliberate act that may override never, a priority label is not."""
    if start_approval(ticket) is not None or (never_start(ticket) is not None and not overriding_never):
        return False
    approve_start(ticket, by=by, source=source)
    return True


class SelfRepair:
    """The factory's own repair of a fault it found: it never raises a start card."""

    @staticmethod
    def filed(ticket: Ticket) -> bool:
        """Starts with no card: the monitor's ticket or a row its own loops raised, where the deployment lets it act."""
        acting = switch_value(SELF_IMPROVE_ACT_SETTING) != OFF
        return acting and (
            SelfRepair._monitor_filed(ticket) or _made_by(ticket, lambda kind: kind.raised_by_the_factory)
        )

    @staticmethod
    def held(ticket: Ticket) -> bool:
        """A row the factory's own loops raised while the deployment keeps it off its findings: recorded only."""
        acting = switch_value(SELF_IMPROVE_ACT_SETTING) != OFF
        return not acting and _made_by(ticket, lambda kind: kind.raised_by_the_factory)

    @staticmethod
    def _monitor_filed(ticket: Ticket) -> bool:
        extra = ticket.extra if isinstance(ticket.extra, dict) else {}
        return extra.get("source") == SELF_REPAIR_SOURCE

    @staticmethod
    def open_one(*, besides: Ticket) -> Ticket | None:
        """The monitor's repair already started and not finished; while one is open its next one waits."""
        return (
            Ticket.objects.exclude(pk=besides.pk)
            .exclude(state__in=Ticket.inactive_states())
            .filter(extra__source=SELF_REPAIR_SOURCE, extra__start_approval__source=str(StartSource.SELF_REPAIR))
            .order_by("pk")
            .first()
        )

    @staticmethod
    def approve(ticket: Ticket) -> bool:
        """Approve the factory's own repair: the monitor's one at a time, a loop's row at once; any other still asks."""
        if not SelfRepair.filed(ticket):
            return False
        if SelfRepair._monitor_filed(ticket) and SelfRepair.open_one(besides=ticket) is not None:
            return False
        return approve_start_once(ticket, by=SELF_REPAIR_APPROVER, source=StartSource.SELF_REPAIR)


def refuse_start_forever(ticket: Ticket, *, by: str, source: StartSource = StartSource.CARD) -> None:
    """Ignore *ticket* for good: nothing asks about it again and nothing revives it."""
    ticket.merge_extra(set_keys={NEVER_KEY: _stamp(by, source)}, pop_keys=[APPROVAL_KEY])
    ticket.refresh_from_db()
    if can_proceed(ticket.ignore):
        ticket.ignore()
        ticket.save()


class StartCard:
    @staticmethod
    def marker(ticket: Ticket) -> str:
        return f"{START_TICKET_CARD}{ticket.pk}:"

    @staticmethod
    def is_card(marker: str) -> bool:
        return marker.startswith(START_TICKET_CARD)

    @staticmethod
    def is_out(ticket: Ticket) -> bool:
        return DeferredQuestion.owner_pending().filter(dedupe_marker__startswith=StartCard.marker(ticket)).exists()

    @staticmethod
    def own_follow_up(ticket: Ticket) -> bool:
        """A row of a follow-up an agent recorded for the factory itself: its own check may settle it unasked."""
        return _made_by(ticket, lambda kind: kind.recorded_by_an_agent)

    @staticmethod
    def never_raised_for(ticket: Ticket) -> bool:
        """A directive's interpret row: its ratify card is the only question about it, never a start card."""
        return _loop_row(ticket)[0] == INTERPRET_KIND


def register_loop_row_kind(kind: str, row_kind: LoopRowKind) -> None:
    """Allow a kind of loop row (its anchor fragment before ``=``) and say who made a row of it."""
    _LOOP_ROW_KINDS[kind] = row_kind


def _loop_row(ticket: Ticket) -> tuple[str, int | None]:
    """The one parse of a row on the internal anchor: its kind, and its number when it names one."""
    kind, key = umbrella_row(ticket.issue_url)
    return kind, int(key) if key.isascii() and key.isdecimal() else None


def _made_by(ticket: Ticket, maker: Callable[[LoopRowKind], Callable[[int], bool]]) -> bool:
    kind, key = _loop_row(ticket)
    row_kind = _LOOP_ROW_KINDS.get(kind)
    return row_kind is not None and key is not None and maker(row_kind)(key)


def starts_without_approval(ticket: Ticket) -> bool:
    """A loop's schedule-only row, or an admin's own row on the internal anchor, is never held and never asked.

    A schedule-only row carries no work: whether its loop runs is the active preset's answer. The allowlist is
    ``_LOOP_ROW_KINDS``: a kind of row is on it only with a lookup of the admin's words that made it.
    An unknown or missing kind, a row of another person's words and a conversation row are not exempt, so they wait for
    their card. Both the gate (``_held``) and the card sweep ask this, so what is not held is never asked about.
    """
    return is_cadence_anchor_url(ticket.issue_url) or _made_by(ticket, lambda kind: kind.made_by_an_admin)


def _starts_with_its_merge_request(ticket: Ticket) -> bool:
    """An author ticket's approval covers the work on its merge request; our own or a colleague's may have none."""
    ref = pr_ref_from_url(ticket.issue_url)
    if ref is None:
        return False
    owner = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=ticket.issue_url)
    if owner is None or owner.pk == ticket.pk:
        return classed_to_start_without_author(ticket.extra)
    return start_approval(owner) is not None


def start_refusal(ticket: Ticket, *, phase: str = "", admin_message: bool = False) -> str | None:
    """Why no *phase* task may be created on *ticket*; ``None`` once an admin approved its start.

    *admin_message* is true only for work answering an admin's live message, or their answer to a conversation task.
    """
    if (
        phase in CARD_SERVING_PHASES
        or _proves_an_open_merge_request(ticket, phase=phase)
        or _judges_a_cleared_merge(ticket, phase=phase)
    ):
        return None
    return _held(ticket, admin_message=admin_message)


def _proves_an_open_merge_request(ticket: Ticket, *, phase: str) -> bool:
    """An e2e run on a merge request already open starts no work: it proves the change that request shows."""
    return normalize_phase(phase) == E2E_PHASE and never_start(ticket) is None and has_open_merge_request(ticket)


def _judges_a_cleared_merge(ticket: Ticket, *, phase: str) -> bool:
    """The merge critic of a head someone already cleared for merge starts no work: it judges that merge."""
    return (
        normalize_phase(phase) == CRITIC_PHASE
        and never_start(ticket) is None
        and any(clear.is_actionable() for clear in MergeClear.objects.filter(ticket=ticket, consumed_at__isnull=True))
    )


def _held(ticket: Ticket, *, admin_message: bool) -> str | None:
    if ticket.is_standing_conversation():
        return None if admin_message else "only an admin's live direct message starts work on the conversation"
    if never_start(ticket) is not None:
        return f"an admin answered never on ticket {ticket.pk}; it is not started again"
    if start_approval(ticket) is not None or starts_without_approval(ticket) or _starts_with_its_merge_request(ticket):
        return None
    if StartCard.is_out(ticket):
        return f"ticket {ticket.pk} waits for an admin's yes on its start card"
    if ticket.role == Ticket.Role.REVIEWER:
        return (
            f"ticket {ticket.pk} is a review: it has no start card and starts only when its author ticket is approved"
            " or it is classed as our own merge request or a colleague's request"
        )
    why = (
        "the deployment keeps the factory off its own findings"
        if SelfRepair.held(ticket)
        else "its start card is not raised yet"
    )
    return f"ticket {ticket.pk} is held: {why}"


def refuse_unapproved_start(ticket: Ticket, *, phase: str = "", admin_message: bool = False) -> None:
    if (refusal := start_refusal(ticket, phase=phase, admin_message=admin_message)) is not None:
        raise StartNotApprovedError(refusal)


__all__ = [
    "APPROVAL_KEY",
    "NEVER_KEY",
    "SELF_REPAIR_SOURCE",
    "LoopRowKind",
    "SelfRepair",
    "StartCard",
    "StartSource",
    "approve_start",
    "approve_start_once",
    "is_live_message",
    "never_start",
    "refuse_start_forever",
    "refuse_unapproved_start",
    "register_loop_row_kind",
    "start_approval",
    "start_refusal",
    "starts_without_approval",
]
