"""Who may start an automatic review of a colleague's merge request, and how many per day.

The decision is split in two. The reads that need a forge or Slack
(:func:`~teatree.core.review.pr_open_state.read_admission_facts`) happen before the mint's write
window opens and arrive here as :class:`AdmissionFacts`. :func:`review_admission_declined` only
reads and writes the database, so it can share the write window with the task creation that
consumes the slot it counts. A repair sweep reads the facts of each ticket before its own window
through :func:`preread_admission_facts`.
"""

import logging
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from teatree.config import get_effective_settings
from teatree.config.phase_names import REVIEW_PHASES
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.review_origin import AUTOMATIC, DIRECT, MANUAL, ORIGIN_KEY, OWN, classed_as_own_request
from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    HEAD_SUPERSEDED_PREFIX,
    SUPERSEDED_PREFIX,
    FailureKind,
)
from teatree.core.models.loop_schedule import owner_zone
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import BILLED_COLUMNS, TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.usage_window_state import PARK_ERROR_PREFIXES
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

logger = logging.getLogger(__name__)

#: A review run that ended in one of these ran no review: cancelled, superseded, or its issue closed.
NO_REVIEW_PREFIXES = (CANCELLED_PREFIX, SUPERSEDED_PREFIX, HEAD_SUPERSEDED_PREFIX, f"{FailureKind.ISSUE_CLOSED}: ")
_REVIEW_SKIPPED_KEY = "review_skipped"
# The cost ledger's own test of an attempt that billed nothing, plus no lane: an in-session run records a lane.
_RAN_NO_TURN = Q(usage_unknown=False, lane="", **{f"{column}__isnull": True for column in BILLED_COLUMNS})
SLOT_DAY_KEY = "review_slot_day"
SKIP_DAY_KEY = "review_skip_day"
SKIP_REASON_KEY = "review_skip_reason"
SKIP_HEAD_KEY = "review_skip_head"
HELD_REASON = "away hours: colleague reviews run in present hours"
STOPPED_REASON = "the owner stopped its review; it waits until they ask for it again"
UNREADABLE_REASON = "unreadable merge request"
UNCHECKED_REASON = "not checked while the daily cap was full; offered again"


@dataclass(frozen=True, slots=True)
class AdmissionFacts:
    """What the reads before the write window found out about one review request.

    ``manual``: the owner asked by hand (a review-assignment row or an answered owner question).
    ``own``: the merge request is the owner's or the factory's own, which this admission leaves alone.
    ``held``: the posture forbids colleague reviews now. ``assigned``: the owner is a forge
    reviewer or assignee, or was on an earlier head. ``skip_reason``: why an automatic request
    is not pristine, empty when it is. ``checked``: whether the pristine rules were read at all;
    they are not while the cap is full, so a slot that opens before the decision admits nothing.
    ``continuing``: its review was admitted at the live head and goes on there, outside the cap and on its first slot.
    ``again``: the factory reviewed it at another head, so it is reviewed again whoever looked since, inside the cap.
    ``refusal``: why no class of request is reviewed now: the owner stopped its run and has not asked again since.
    """

    manual: bool = False
    own: bool = False
    held: bool = False
    assigned: bool = False
    skip_reason: str = ""
    checked: bool = True
    continuing: bool = False
    again: bool = False
    refusal: str = ""

    def stands(self, reason: str) -> bool:
        """Whether *reason* holds the head it was read at until that head moves; a failed read or full cap does not."""
        if reason == UNREADABLE_REASON:
            return False
        return reason in {self.refusal, HELD_REASON} or ((self.continuing or self.again) and reason == self.skip_reason)

    def automatic_wait_reason(self, locked: Ticket, today: date) -> str:
        """Why an automatic request waits, or an empty string when it is admitted."""
        if self.held:
            return HELD_REASON
        if self.skip_reason:
            return self.skip_reason
        if self.continuing:
            return ""
        # Different tickets share today's slots. Hold the count stable until the enclosing mint commits its task.
        advisory_transaction_lock(f"automatic-review-slots:{today.isoformat()}")
        if not daily_slot_open(locked, day=today):
            return f"daily cap {_review_auto_daily_cap(locked)} reached"
        return "" if self.checked else UNCHECKED_REASON


_PREREAD: ContextVar[dict[int, AdmissionFacts] | None] = ContextVar("review_admission_preread", default=None)


def read_admission_facts(ticket: Ticket) -> AdmissionFacts:
    """The forge and Slack reads of the admission, made before the mint's write window opens.

    Inside :func:`preread_admission_facts` the facts read before the window are returned instead.
    """
    preread = _PREREAD.get()
    if preread is not None and ticket.pk in preread:
        return preread[ticket.pk]
    return cast("AdmissionFacts", get_resolver("review_admission_facts")(ticket))


@contextmanager
def preread_admission_facts(tickets: Iterable[Ticket]) -> Iterator[None]:
    """Read the facts of the reviewer *tickets* now, for a write window that opens inside this block."""
    facts = {
        ticket.pk: cast("AdmissionFacts", get_resolver("review_admission_facts")(ticket))
        for ticket in tickets
        if ticket.role == Ticket.Role.REVIEWER
    }
    token = _PREREAD.set(facts)
    try:
        yield
    finally:
        _PREREAD.reset(token)


def reviewer_tickets(*, slug: str, pr_id: int, pr_url: str = "") -> list[Ticket]:
    """The reviewer-role tickets matching the request and its forge when the URL is known."""
    wanted = pr_ref_from_url(pr_url) or PrRef(slug=slug, pr_id=pr_id, host_kind="")
    [found] = reviewer_tickets_by_ref([wanted])
    return found


def reviewer_tickets_by_ref(wanted: Sequence[PrRef]) -> list[list[Ticket]]:
    """The reviewer-role tickets of each request in *wanted*, in its order, read in one query."""
    if not wanted:
        return []
    numbered = Q()
    for ref in wanted:
        numbered |= Q(issue_url__iendswith=f"/{ref.pr_id}")
    candidates = Ticket.objects.filter(numbered, role=Ticket.Role.REVIEWER)
    parsed = [(ticket, ref) for ticket in candidates if (ref := pr_ref_from_url(ticket.issue_url)) is not None]
    return [[ticket for ticket, ref in parsed if ref.same_pr(one)] for one in wanted]


def colleague_review_held_by_posture() -> bool:
    """Whether the active posture forbids reviewing colleagues' merge requests right now.

    The answer is the registered ``colleague_review_held`` resolver: the model layer cannot import the posture.
    """
    return bool(get_resolver("colleague_review_held")())


def _review_auto_daily_cap(ticket: Ticket) -> int:
    return get_effective_settings(ticket.overlay or None).review_auto_daily_cap


def _owner_today() -> date:
    return timezone.now().astimezone(owner_zone()).date()


def _automatic_tickets_today(day: date) -> QuerySet[Ticket]:
    """The reviewer tickets the admission stamped with *day* as automatic, with a review task since its local midnight.

    Only a ticket the admission gave a slot today counts (it carries today's date): an own merge
    request, a review enqueued by hand, a task enqueued by hand on a ticket admitted earlier and a ticket from
    before this admission never took today's slot. A task counts unless every recorded attempt ran no review:
    one that ended cancelled, superseded, head-superseded, retired as not owed or because its ticket finished,
    and ran no turn (no billed spend, no turn with unreadable spend, no lane). A run cancelled mid-way or
    refused for a moved head ran turns, so it keeps its slot. A park before a turn is not a run: it neither
    frees a slot nor stops a later retirement from freeing it.
    """
    start = datetime.combine(day, time.min, tzinfo=owner_zone())
    no_review = Q(result__has_key=_REVIEW_SKIPPED_KEY)
    for prefix in NO_REVIEW_PREFIXES:
        no_review |= Q(error__startswith=prefix)
    parked = Q()
    for prefix in PARK_ERROR_PREFIXES:
        parked |= Q(error__startswith=prefix)
    no_review &= _RAN_NO_TURN
    parked &= _RAN_NO_TURN
    ran = TaskAttempt.objects.effective().exclude(no_review | parked).values("task_id")
    cancelled = TaskAttempt.objects.effective().filter(no_review).values("task_id")
    tasks = Task.objects.filter(phase__in=REVIEW_PHASES, created_at__gte=start).filter(
        Q(pk__in=ran) | ~Q(pk__in=cancelled)
    )
    return Ticket.objects.filter(
        role=Ticket.Role.REVIEWER,
        pk__in=tasks.values("ticket_id"),
        **{f"extra__{ORIGIN_KEY}": AUTOMATIC, f"extra__{SLOT_DAY_KEY}": day.isoformat()},
    )


def daily_slot_open(ticket: Ticket, *, day: date | None = None) -> bool:
    """Whether *ticket* may take an automatic slot today: it already holds one, or fewer than the cap are taken."""
    cap = _review_auto_daily_cap(ticket)
    if cap <= 0:
        return False
    counted = _automatic_tickets_today(day or _owner_today())
    return counted.filter(pk=ticket.pk).exists() or counted.count() < cap


def automatic_slots_taken_today(overlay: str) -> int:
    return _automatic_tickets_today(_owner_today()).filter(overlay=overlay).count()


@transaction.atomic
def review_admission_declined(ticket: Ticket, facts: AdmissionFacts, *, head_sha: str = "") -> bool:
    """Whether no review task may be minted for *ticket* now; reads and writes the database only.

    An own merge request is not decided here. A manual request is never held and never counted. A request
    that names the owner on the forge is never counted, and waits for present hours. An automatic request
    needs present hours, a pristine merge request and a free slot, and only an admitted one takes the slot.
    Every class is remembered on the locked row, also while the request waits, so a stale scanner object
    cannot forget it and a manual request stays manual after its assignment or answer is gone. A reason that stands
    (:meth:`AdmissionFacts.stands`) remembers *head_sha* as the head it waits at (:func:`hold_at`).
    """
    locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
    today = _owner_today()
    origin, reason = _classify(locked, facts, today)
    if reason:
        _remember(ticket, locked, origin)
        _skip(ticket, locked, reason, today=today, held_head=head_sha if facts.stands(reason) else "")
        return True
    _admit(ticket, locked, origin=origin, today=today if not facts.continuing else None)
    return False


def _classify(locked: Ticket, facts: AdmissionFacts, today: date) -> tuple[str, str]:
    """The origin to remember and the reason to wait; a non-empty reason means no review now."""
    origin = locked.extra.get(ORIGIN_KEY)
    if facts.own or classed_as_own_request(locked.extra):
        return OWN, ""
    if facts.refusal:
        return "", facts.refusal
    if facts.manual or origin == MANUAL:
        return MANUAL, ""
    if facts.assigned or origin == DIRECT:
        return DIRECT, HELD_REASON if facts.held else facts.skip_reason
    return AUTOMATIC, facts.automatic_wait_reason(locked, today)


def hold_at(ticket: Ticket, head: str) -> str:
    """Why the review of *ticket* is held at *head* until that head moves, else ``""``.

    A lifted posture or stop holds none; the stop is read through the ``owner_stop_stands`` resolver, as the posture is.
    """
    extra = ticket.extra or {}
    held, reason = extra.get(SKIP_HEAD_KEY), extra.get(SKIP_REASON_KEY)
    if not head or not isinstance(held, str) or held.casefold() != head.casefold() or not isinstance(reason, str):
        return ""
    if reason == HELD_REASON and not colleague_review_held_by_posture():
        return ""
    return "" if reason == STOPPED_REASON and not get_resolver("owner_stop_stands")(ticket) else reason


def class_as_our_merge_request(ticket: Ticket | None) -> None:
    """Class *ticket*, keyed on a merge request the factory or the owner authored, as our own: its work needs no card.

    Its review and its fix rounds follow our open merge request up whatever starts are paused; a "never" still holds.
    """
    if (
        ticket is not None
        and pr_ref_from_url(ticket.issue_url) is not None
        and not classed_as_own_request(ticket.extra)
    ):
        ticket.merge_extra(set_keys={ORIGIN_KEY: OWN})


@transaction.atomic
def record_review_skip(ticket: Ticket, reason: str, *, head_sha: str = "") -> None:
    """The one log line and the stored reason for a merge request that is not reviewed, held at *head_sha* if named."""
    locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
    _skip(ticket, locked, reason, today=_owner_today(), held_head=head_sha)


def _remember(ticket: Ticket, locked: Ticket, origin: str) -> None:
    """Store the class of a request that waits, except the automatic class: only an admitted ticket is one."""
    if origin and origin != AUTOMATIC and locked.extra.get(ORIGIN_KEY) != origin:
        ticket.merge_extra(set_keys={ORIGIN_KEY: origin})


def _admit(ticket: Ticket, locked: Ticket, *, origin: str, today: date | None) -> None:
    """Remember the class, and give an automatic request *today*'s slot; ``None`` keeps the slot it started on."""
    set_keys: TicketExtra = {ORIGIN_KEY: origin} if origin and locked.extra.get(ORIGIN_KEY) != origin else {}
    slot_day = today.isoformat() if today is not None else locked.extra.get(SLOT_DAY_KEY)
    if origin == AUTOMATIC and slot_day and locked.extra.get(SLOT_DAY_KEY) != slot_day:
        set_keys[SLOT_DAY_KEY] = slot_day
    pop_keys = [key for key in (SKIP_REASON_KEY, SKIP_HEAD_KEY) if key in locked.extra]
    if set_keys or pop_keys:
        ticket.merge_extra(set_keys=set_keys, pop_keys=pop_keys)


def _skip(ticket: Ticket, locked: Ticket, reason: str, *, today: date, held_head: str = "") -> None:
    """One activity-log line per skipped merge request and day; the stored reason and held head are the current ones.

    A ticket held in away hours that later meets the cap shows the cap, without a second line.
    """
    day = today.isoformat()
    set_keys: TicketExtra = {}
    if locked.extra.get(SKIP_DAY_KEY) != day:
        set_keys[SKIP_DAY_KEY] = day
        logger.info("review_admission: %s skipped: %s; %s", ticket.issue_url, reason, day)
    if locked.extra.get(SKIP_REASON_KEY) != reason:
        set_keys[SKIP_REASON_KEY] = reason
    if held_head and locked.extra.get(SKIP_HEAD_KEY) != held_head:
        set_keys[SKIP_HEAD_KEY] = held_head
    pop_keys = [SKIP_HEAD_KEY] if not held_head and SKIP_HEAD_KEY in locked.extra else []
    if set_keys or pop_keys:
        ticket.merge_extra(set_keys=set_keys, pop_keys=pop_keys)
