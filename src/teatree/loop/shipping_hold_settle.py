"""Bounded recurring settlement of reviews held for uncertain shipping evidence."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils import timezone
from django_fsm import can_proceed

from teatree.core.factory.held_review_card import (
    ADMIN_RECODES,
    ADMIN_SHIPS,
    admin_chose_to_recode,
    admin_chose_to_ship,
    ask_about_overdue_holds,
)
from teatree.core.managers_task_claim import redispatch_window
from teatree.core.models.owner_grant import UNSHIPPED_WORK_RULE
from teatree.core.models.shippable_work import ShippableWork, shippable_work_of
from teatree.core.models.shipping_hold import held_author_tickets, shipping_hold_of
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.models.ticket_status import pr_open_hold
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError
from teatree.core.models.types import ShippingHold
from teatree.core.models.worktree import Worktree
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.loop.shipping_hold_evidence import checkout_named_for, disk_evidence, forge_evidence, has_issue_project

logger = logging.getLogger(__name__)
RECHECK_INTERVAL = timedelta(minutes=15)
PER_PASS_CAP = 10
NOTHING_TO_SHIP = "nothing to ship: its rows, checkouts and forge branches hold no change a merged request missed"
NOTHING_ANYWHERE = "nothing to ship: no issue, no branch, no checkout and no open merge request"
SHIPPING_QUEUED = "its shipping task is already queued"
UNCOMMITTED_ONLY = "recorded checkout {path} holds changes to tracked files that are not committed"


@dataclass(frozen=True)
class Settlement:
    ticket_pk: int
    action: str
    reason: str
    observed_worktrees: frozenset[tuple[int, str, str, str]] = frozenset()
    observed_branch: str = ""
    unshipped: str = ""


class SettlementPassError(RuntimeError):
    def __init__(self, message: str, applied: list[Settlement]) -> None:
        super().__init__(message)
        self.applied = tuple(applied)


def _worktree_snapshot(rows: list[Worktree]) -> frozenset[tuple[int, str, str, str]]:
    return frozenset(
        (row.pk, row.repo_path, row.branch, str((row.extra or {}).get("worktree_path") or "")) for row in rows
    )


def _checked_at(ticket: Ticket) -> datetime | None:
    hold = shipping_hold_of(ticket) or {}
    try:
        stamp = datetime.fromisoformat(str(hold.get("checked_at") or ""))
        return timezone.make_aware(stamp) if timezone.is_naive(stamp) else stamp
    except ValueError:
        return None


def _release_or_unknown(ticket: Ticket, rows: list[Worktree]) -> tuple[Settlement | None, str]:
    if ticket.tasks.filter(phase="shipping", status__in=Task.Status.active()).exists():
        return Settlement(ticket.pk, "release", SHIPPING_QUEUED), ""
    unknown = ""
    uncommitted: Settlement | None = None
    for row in rows:
        try:
            work = shippable_work_of(row)
        except WorktreeProbeUnverifiableError as exc:
            unknown = f"git ({exc})"
            continue
        if work is ShippableWork.COMMITS:
            return Settlement(ticket.pk, "release", f"recorded checkout {row.worktree_path}"), ""
        if work is ShippableWork.UNCOMMITTED and uncommitted is None:
            uncommitted = Settlement(ticket.pk, "code", UNCOMMITTED_ONLY.format(path=row.worktree_path))
    return uncommitted, unknown


def _hold_on_evidence(ticket: Ticket, rows: list[Worktree], branch: str, unknown: str) -> Settlement | None:
    if has_open_merge_request(ticket):
        return Settlement(ticket.pk, "hold", "an open merge request")
    if not has_issue_project(ticket):
        unknown = unknown or ("no issue to look its branch up in" if rows or branch else "")
        unknown = unknown or checkout_named_for(ticket).unverified
        return Settlement(ticket.pk, "hold", f"unverified: {unknown}") if unknown else None
    disk = disk_evidence(ticket)
    if disk.found:
        return Settlement(ticket.pk, "hold", disk.found, unshipped=disk.found)
    forge = forge_evidence(ticket)
    if forge.found:
        return Settlement(ticket.pk, "hold", forge.found, unshipped=forge.found)
    unknown = unknown or disk.unverified or forge.unverified
    return Settlement(ticket.pk, "hold", f"unverified: {unknown}") if unknown else None


def _decide(ticket: Ticket) -> Settlement:
    rows = list(ticket.worktrees.all())
    released, unknown = _release_or_unknown(ticket, rows)
    if released is not None:
        return released
    branch = str((ticket.extra or {}).get("branch") or "")
    if (held := _hold_on_evidence(ticket, rows, branch, unknown)) is not None:
        return held
    reason = NOTHING_TO_SHIP if has_issue_project(ticket) else NOTHING_ANYWHERE
    return Settlement(ticket.pk, "ignore", reason, _worktree_snapshot(rows), branch)


def _ignore_still_stands(ticket: Ticket, result: Settlement) -> Settlement:
    """*result* when the rows and branch it read are unchanged under the lock, else a hold naming what moved."""
    current_rows = list(ticket.worktrees.select_for_update())  # select-for-update: caller-atomic
    if _worktree_snapshot(current_rows) != result.observed_worktrees:
        return Settlement(ticket.pk, "hold", "worktree rows changed; awaiting the workspace and forge check")
    if str((ticket.extra or {}).get("branch") or "") != result.observed_branch:
        return Settlement(ticket.pk, "hold", "recorded branch changed; awaiting the forge check")
    return result


def _queue_a_coding_round(ticket: Ticket, reason: str) -> None:
    """Back to coding on the recorded plan when there is one, so an agent commits what ships."""
    (ticket.recode if can_proceed(ticket.recode) else ticket.rework)()
    ticket.save()
    ticket.schedule_implementing(
        "coding",
        reason=(
            f"The {reason}, so the shipping hold can neither ship nor retire the ticket. Rule 1 applies: "
            f"{UNSHIPPED_WORK_RULE}. Commit what ships on the ticket branch so it is tested and reviewed, and "
            "revert a wrong part in a commit that says why, next to that work. If all of it was wrong to write, "
            "change nothing and say why in the result: work on no remote is discarded only on the owner's card."
        ),
    )


def _as_it_stands(ticket: Ticket, result: Settlement) -> Settlement:
    """*result* as the locked ticket allows it now: an admin's choice, or a wait that still stands."""
    if result.action == "ignore":
        result = _ignore_still_stands(ticket, result)
    if result.action == "hold" and admin_chose_to_ship(ticket):
        result = Settlement(ticket.pk, "release", ADMIN_SHIPS)
    elif result.action == "hold" and admin_chose_to_recode(ticket):
        result = Settlement(ticket.pk, "code", ADMIN_RECODES)
    # A merge request waiting on an admin keeps its hold: releasing it would only raise on the mint.
    if result.action == "release" and (waiting := pr_open_hold(ticket)):
        return Settlement(ticket.pk, "hold", f"{HELD_MERGE_REQUEST}{waiting}")
    return result


def _apply_settlement(ticket_pk: int, result: Settlement, *, now: datetime) -> Settlement | None:
    with redispatch_window() as refusal:
        if refusal:
            return None
        ticket = Ticket.objects.select_for_update().get(pk=ticket_pk)  # select-for-update: caller-atomic
        hold = shipping_hold_of(ticket)
        if ticket.state != Ticket.State.SELF_REVIEWED or hold is None or ticket.active_wait(now):
            return None
        if (checked := _checked_at(ticket)) is not None and now - checked < RECHECK_INTERVAL:
            return None
        result = _as_it_stands(ticket, result)
        if result.action == "release":
            ticket.merge_extra(pop_keys=["shipping_hold"])
            ticket.schedule_shipping()
        elif result.action == "code":
            _queue_a_coding_round(ticket, result.reason)
        elif result.action == "ignore":
            ticket.merge_extra(set_keys={"shipping_skipped": hold["skipped"]}, pop_keys=["shipping_hold"])
            ticket.ignore()
            ticket.save()
            ticket.append_context(f"Retired by the shipping-hold check: {result.reason}. Nothing was deleted.")
        else:
            updated = ShippingHold(
                reason=result.reason,
                skipped=hold["skipped"],
                held_at=hold["held_at"],
                checked_at=now.isoformat(),
                unshipped=result.unshipped,
            )
            ticket.merge_extra(set_keys={"shipping_hold": updated})
        return result


def settle_held_tickets(*, dry_run: bool = False, now: datetime | None = None) -> list[Settlement]:
    current = now or timezone.now()
    due = [
        ticket
        for ticket in held_author_tickets()
        if not ticket.active_wait(current)
        and ((checked := _checked_at(ticket)) is None or current - checked >= RECHECK_INTERVAL)
    ]
    due.sort(key=lambda ticket: (_checked_at(ticket) or datetime.min.replace(tzinfo=current.tzinfo), ticket.pk))
    results = []
    failures = []
    for ticket in due[:PER_PASS_CAP]:
        try:
            result = _decide(ticket)
            if dry_run:
                results.append(result)
            elif applied := _apply_settlement(ticket.pk, result, now=current):
                results.append(applied)
        except Exception as exc:
            logger.exception("Shipping-hold settlement failed for ticket %s", ticket.pk)
            failures.append(f"{ticket.pk}: {type(exc).__name__}: {exc}")
            if not dry_run:
                try:
                    _apply_settlement(
                        ticket.pk,
                        Settlement(ticket.pk, "hold", f"unverified: settlement failed ({type(exc).__name__}: {exc})"),
                        now=current,
                    )
                except Exception as stamp_error:
                    logger.exception("Shipping-hold failure stamp failed for ticket %s", ticket.pk)
                    failures.append(f"{ticket.pk} stamp: {type(stamp_error).__name__}: {stamp_error}")
    if not dry_run:
        try:
            ask_about_overdue_holds(current)
        except Exception as exc:
            logger.exception("Shipping-hold overdue question failed")
            failures.append(f"overdue question: {type(exc).__name__}: {exc}")
    if failures:
        msg = f"shipping-hold settlement failed: {'; '.join(failures)}"
        raise SettlementPassError(msg, results)
    return results
