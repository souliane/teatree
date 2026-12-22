import datetime as dt
from typing import TYPE_CHECKING, Final, Literal, TypedDict, cast

from django.apps import apps
from django.db import transaction
from django.db.models import DateTimeField, Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Now
from django.utils import timezone
from django_fsm import TransitionNotAllowed, transition

from teatree.core.modelkit.phases import CARD_SERVING_PHASES
from teatree.core.models.errors import InvalidTransitionError, TicketWaitingError
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.models.ticket_data import TicketFacet
from teatree.core.models.wait_types import TicketWait

if TYPE_CHECKING:
    from teatree.core.models.e2e_bypass import E2EBypassApproval
    from teatree.core.models.merge_void import MergeVoid
    from teatree.core.models.ticket import Ticket


PR_OPEN_HOLD_KEY: Final = "pr_open_hold"
SHIPPING_HOLD_KEY: Final = "shipping_hold"
RECORDED_WAIT_KEY: Final = "recorded_wait"
#: Who the started-ticket sweep records its own waits as; every other wait is a person's or a run's.
SWEEP_SET_BY: Final = "started-ticket-sweep"
SHIP_CHECKS_KEY: Final = "ship_checks"
#: The browser check's name in an answer of the ship checks; a person's waiver for the commit lifts its refusal.
BROWSER_CHECK: Final = "visual_qa"


TAKEN_AS_OURS: Final = "take_as_our_merge_request"
_REVIEW_OF_SOMEONE_ELSES_MERGE_REQUEST: Final = ("self_pr_review_variant", "reviewed_sha", "discharged_sha")


def taken_as_ours_at(ticket: "Ticket") -> dt.datetime | None:
    """When the ticket was last taken as our own merge request: what its row counted before then was a review."""
    return (
        ticket.transitions.filter(triggered_by=TAKEN_AS_OURS)
        .order_by("-created_at", "-pk")
        .values_list("created_at", flat=True)
        .first()
    )


def pr_open_hold(ticket: "Ticket") -> str:
    """Why the merge request of *ticket* waits for an admin's answer, or ``""`` when nothing holds it."""
    raw = (ticket.extra or {}).get(PR_OPEN_HOLD_KEY)
    return str(raw.get("reason") or "an admin's answer") if isinstance(raw, dict) else ""


class ShipChecksAnswer(TypedDict, total=False):
    """What the ship checks said about one commit; ``waived`` says why a person had the change's checks skipped."""

    refused_by: str
    refusal: str
    waived: str
    at: str


def record_ship_checks(
    ticket: "Ticket", head: str, *, refused_by: str = "", refusal: str = "", waived: str = ""
) -> None:
    """Keep the ship checks' answer for *head*; a head git could not read gets none, so nothing opens on it.

    ``core/management/commands/_ship/checks.py`` runs the checks. Every other route that opens a pull request reads
    the answer, and a commit without one was never checked.
    """
    if not head:
        return
    answer = {"refused_by": refused_by, "refusal": refusal, "waived": waived, "at": timezone.now().isoformat()}
    ticket.merge_extra(merge_into_dicts={SHIP_CHECKS_KEY: {head: answer}})


def ship_checks_answer(ticket: "Ticket", head: str) -> ShipChecksAnswer | None:
    answers = (ticket.extra or {}).get(SHIP_CHECKS_KEY)
    answer = answers.get(head) if head and isinstance(answers, dict) else None
    return cast("ShipChecksAnswer", answer) if isinstance(answer, dict) else None


def standing_ship_refusal(ticket: "Ticket", head: str) -> str:
    """Why the ship checks refused *head*, or ``""`` when they passed it, never ran, or a person waived what refused."""
    answer = ship_checks_answer(ticket, head) or {}
    refusal = answer.get("refusal") or ""
    if refusal and answer.get("refused_by") == BROWSER_CHECK and browser_check_waived(ticket, head):
        return ""
    return refusal


def browser_check_waived(ticket: "Ticket", head: str) -> bool:
    waivers = cast("type[E2EBypassApproval]", apps.get_model("core", "E2EBypassApproval"))
    return waivers.allowed_row_exists(ticket, head, used_counts=True)


class TicketStatusModel(TicketFacet):
    """The small status corrections: remote-missing marking, unignore, the hold, merge void, merge with PR open."""

    recorded_wait_deadline = DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True

    def work_wait_reason(self, *, phase: str, now: dt.datetime | None = None) -> str:
        if phase in CARD_SERVING_PHASES:
            return ""
        if self.state == self.State.ON_HOLD:
            return f"ticket {self.pk} is {self._held_by()}; no task starts before an admin releases it"
        if (wait := self.active_wait(now)) is not None:
            why = f"{wait['reason']}, set by {wait['set_by']}" if wait.get("set_by") else wait["reason"]
            return f"ticket {self.pk} waits until {wait['until']} ({why}); no task starts before it"
        return ""

    def refuse_waiting_work(self, *, phase: str) -> None:
        if reason := self.work_wait_reason(phase=phase):
            raise TicketWaitingError(reason)

    @classmethod
    def without_waiting_work(cls, tasks: QuerySet, now: dt.datetime | None = None) -> QuerySet:
        ticket_model = cast("type[Ticket]", cls)
        waiting = ticket_model.objects.filter(pk=OuterRef("ticket_id")).filter(
            Q(state=ticket_model.State.ON_HOLD) | Q(recorded_wait_deadline__gt=Now() if now is None else now)
        )
        return tasks.exclude(Q(Exists(waiting)) & ~Q(phase__in=CARD_SERVING_PHASES))

    def active_wait(self, now: dt.datetime | None = None) -> TicketWait | None:
        until = self.wait_until()
        return self._recorded_wait() if until is not None and until > (now or timezone.now()) else None

    def wait_until(self) -> dt.datetime | None:
        """The recorded wait's expiry, lapsed or not."""
        return self.recorded_wait_deadline

    def wait_set_at(self, *, by: str) -> dt.datetime | None:
        """When the recorded wait was set, if *by* set it."""
        wait = self._recorded_wait()
        return self._wait_instant("set_at") if wait is not None and wait.get("set_by") == by else None

    def wait_since(self, *, by: str) -> dt.datetime | None:
        """When the run of waits *by* set began: a renewed wait carries the time of the first one."""
        wait = self._recorded_wait()
        if wait is None or wait.get("set_by") != by:
            return None
        return self._wait_instant("first_set_at") or self._wait_instant("set_at")

    def _recorded_wait(self) -> TicketWait | None:
        raw = self.extra.get(RECORDED_WAIT_KEY) if isinstance(self.extra, dict) else None
        if not isinstance(raw, dict) or not isinstance(raw.get("reason"), str) or not raw["reason"].strip():
            return None
        return cast("TicketWait", raw)

    def _wait_instant(self, key: Literal["set_at", "first_set_at"]) -> dt.datetime | None:
        wait = self._recorded_wait()
        if wait is None:
            return None
        try:
            instant = dt.datetime.fromisoformat(str(wait.get(key, "")))
        except ValueError:
            return None
        return None if timezone.is_naive(instant) else instant

    def record_wait(
        self: "Ticket", reason: str, *, until: dt.datetime, set_by: str, since: dt.datetime | None = None
    ) -> TicketWait:
        now = timezone.now()
        recorded: TicketWait = {
            "reason": reason,
            "until": until.isoformat(),
            "set_at": now.isoformat(),
            "set_by": set_by,
        }
        if since is not None:
            recorded["first_set_at"] = since.isoformat()
        deadline = until.astimezone(dt.UTC) if reason.strip() and timezone.is_aware(until) else None
        self.merge_extra(set_keys={RECORDED_WAIT_KEY: recorded}, also_set={"recorded_wait_deadline": deadline})
        return recorded

    def release_wait(self: "Ticket", *, set_before: dt.datetime) -> bool:
        """Lift a wait set before *set_before* and report whether it was lifted."""

        def wait_to_release(locked: "Ticket") -> list[str] | None:
            set_at = TicketStatusModel._wait_instant(locked, "set_at")
            return [RECORDED_WAIT_KEY] if set_at is not None and set_at < set_before else None

        return self.merge_extra(pop_keys=wait_to_release, also_set={"recorded_wait_deadline": None})

    def release_sweep_wait(self: "Ticket") -> bool:
        """Lift the wait the sweep recorded for want of evidence, now that new evidence is in; a person's wait stays."""

        def sweeps_own(locked: "Ticket") -> list[str] | None:
            raw = (locked.extra or {}).get(RECORDED_WAIT_KEY)
            return [RECORDED_WAIT_KEY] if isinstance(raw, dict) and raw.get("set_by") == SWEEP_SET_BY else None

        return self.merge_extra(pop_keys=sweeps_own, also_set={"recorded_wait_deadline": None})

    def refuse_held_shipping(self: "Ticket") -> None:
        """Refuse to mint shipping pending worktree evidence or an admin answer, on the locked row."""
        if SHIPPING_HOLD_KEY in (self.extra or {}):
            msg = "shipping held pending worktree and forge evidence"
            raise InvalidTransitionError(msg)
        if hold := pr_open_hold(self):
            msg = f"shipping held: the merge request waits for {hold}"
            raise InvalidTransitionError(msg)

    @transition(field="state", source="pr_opened", target="self_reviewed")
    def withdraw_ship(self) -> None:
        """Take back a ship the checks of the change refused before anything was pushed: no pull request is open."""

    def mark_remote_missing(self) -> None:
        """Targeted UPDATE to set remote_missing; skips the FSM and save() overhead."""
        type(self).objects.filter(pk=self.pk).update(remote_missing=True)
        self.remote_missing = True

    def unignore(self: "Ticket") -> None:
        if self.state != self.State.IGNORED:
            msg = f"Can't unignore from state '{self.state}'"
            raise TransitionNotAllowed(msg)
        extra = self._extra()
        previous = extra.pop("ignored_from", self.State.NOT_STARTED)
        self.extra = extra
        self.state = str(previous)

    @transition(
        field="state",
        source=[
            "not_started",
            "scoped",
            "work_started",
            "plan_recorded",
            "coded",
            "tested",
            "self_reviewed",
            "pr_opened",
            "review_requested",
        ],
        target="on_hold",
    )
    def put_on_hold(self: "Ticket", *, reason: str = "", by: str = "") -> None:
        """Set aside until an admin releases it with ``release_hold``; its tasks, checkouts and issue are kept."""
        extra = self._extra()
        extra["held_from"] = self.state
        extra["hold"] = {"reason": reason, "by": by, "at": timezone.now().isoformat()}
        self.extra = extra

    def release_hold(self: "Ticket") -> None:
        if self.state != self.State.ON_HOLD:
            msg = f"Can't release a hold from state '{self.state}'"
            raise TransitionNotAllowed(msg)
        extra = self._extra()
        extra.pop("hold", None)
        previous, self.state = self.state, str(extra.pop("held_from", self.State.NOT_STARTED))
        self.extra = extra
        self.transitions.create(
            session=self.sessions.order_by("-started_at").first(),
            from_state=previous,
            to_state=self.state,
            triggered_by="release_hold",
        )

    def _held_by(self) -> str:
        hold = (self.extra or {}).get("hold")
        by, reason = (hold.get("by"), hold.get("reason")) if isinstance(hold, dict) else ("", "")
        return "on hold" + (f" by {by}" if by else "") + (f" ({reason})" if reason else "")

    def released_from_hold_since(self: "Ticket", moment: dt.datetime) -> bool:
        return self.transitions.state_edges().filter(from_state=self.State.ON_HOLD, created_at__gt=moment).exists()

    def set_aside_from(self: "Ticket") -> str | None:
        """The state an ignored or held ticket left, through a hold it was ignored from; ``None`` when not set aside."""
        extra = self._extra()
        ignored = self.state == self.State.IGNORED
        left = str(extra.get("ignored_from", self.State.NOT_STARTED)) if ignored else self.state
        if left == self.State.ON_HOLD:
            return str(extra.get("held_from", self.State.NOT_STARTED))
        return left if ignored else None

    def bring_back(self: "Ticket") -> None:
        """Restore an ignored or held ticket to the state it left, lifting a hold it was ignored from too."""
        if self.state == self.State.IGNORED:
            self.unignore()
        if self.state == self.State.ON_HOLD:
            self.release_hold()

    @transition(field="state", source=["merged", "pr_opened"], target="pr_opened", conditions=[has_open_merge_request])
    def reconcile_unmerged(self) -> None:
        """A ticket marked merged while a pull request of its own is still open is still shipped, not merged."""

    def take_as_our_merge_request(self: "Ticket", *, branch: str) -> None:
        """Our own merge request opened outside the ship: its row becomes the author ticket that ships *branch*.

        Not an FSM transition, like ``void_merge``: only the open-merge-request reconcile may take a row this way.
        """
        with transaction.atomic():
            previous = type(self).objects.select_for_update().values_list("state", flat=True).get(pk=self.pk)
            if previous not in self.pre_ship_states() | {self.State.REVIEW_DELIVERED}:
                msg = f"Can't take ticket {self.pk} as our merge request from state '{previous}'"
                raise TransitionNotAllowed(msg)
            self.role, self.state = self.Role.AUTHOR, self.State.PR_OPENED
            self.save(update_fields=["role", "state"])
            self.merge_extra(set_keys={"branch": branch}, pop_keys=list(_REVIEW_OF_SOMEONE_ELSES_MERGE_REQUEST))
            self.transitions.create(
                session=self.sessions.order_by("-started_at").first(),
                from_state=previous,
                to_state=self.state,
                triggered_by=TAKEN_AS_OURS,
            )

    def void_merge(self: "Ticket", void: "MergeVoid") -> str:
        """Not an FSM transition: those are offered on every generic transition surface."""
        if self.state not in self.merged_states():
            msg = f"Can't void a merge from state '{self.state}'"
            raise TransitionNotAllowed(msg)
        if void.pk is None or not void.tickets.filter(pk=self.pk).exists():
            msg = f"No recorded merge void names ticket {self.pk}"
            raise TransitionNotAllowed(msg)
        entry = self.transitions.merge_entry()
        if entry is None:
            msg = f"Ticket {self.pk} has no recorded edge into merged to restore"
            raise TransitionNotAllowed(msg)
        previous, self.state = self.state, entry.from_state
        self.transitions.create(
            session=self.sessions.order_by("-started_at").first(),
            from_state=previous,
            to_state=self.state,
            triggered_by="void_merge",
        )
        return self.state
