"""How many started tickets sit with no task and no reason, and for how long — read by the box probe and doctor."""

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass

import typer

from teatree.started_tickets import shipping_hold
from teatree.started_tickets.verdict import (
    Context,
    Kind,
    Unclassifiable,
    Verdict,
    classify_or_skip,
    rowless_author_tickets,
    started_tickets,
)

logger = logging.getLogger(__name__)

ALERT_AFTER = dt.timedelta(hours=4)
_LISTED = 5


@dataclass(frozen=True, slots=True)
class IdleSummary:
    tickets: tuple[str, ...]
    oldest: dt.timedelta | None
    unclassifiable: tuple[str, ...] = ()

    @property
    def alarming(self) -> bool:
        return self.oldest is not None and self.oldest > ALERT_AFTER

    @property
    def all_accounted_for(self) -> bool:
        return not self.tickets and not self.unclassifiable

    def describe(self) -> str:
        if self.all_accounted_for:
            return "every started ticket is working or waiting with a recorded reason"
        age = f"{self.oldest.total_seconds() / 3600:.1f}h" if self.oldest is not None else "an unknown time"
        idle = f"{len(self.tickets)} started ticket(s) idle without a reason, the oldest for {age}"
        unread = f"{len(self.unclassifiable)} started ticket(s) unclassifiable"
        return "; ".join(
            f"{label}: {_listed(names)}"
            for label, names in ((idle, self.tickets), (unread, self.unclassifiable))
            if names
        )


def _listed(names: tuple[str, ...]) -> str:
    return ", ".join(names[:_LISTED]) + (" …" if len(names) > _LISTED else "")


def idle_summary() -> IdleSummary:
    ctx = Context.build()
    unexplained: list[Verdict] = []
    unclassifiable: list[str] = []
    for ticket in started_tickets():
        result = classify_or_skip(ticket, ctx)
        if isinstance(result, Unclassifiable):
            unclassifiable.append(shipping_hold.ticket_name(ticket))
        elif result is not None and result.unexplained(ctx.now):
            unexplained.append(result)
    ages = [ctx.now - v.idle_since for v in unexplained if v.idle_since is not None]
    names = tuple(_named(v) for v in unexplained)
    return IdleSummary(tickets=names, oldest=max(ages, default=None), unclassifiable=tuple(unclassifiable))


def _named(verdict: Verdict) -> str:
    name = shipping_hold.ticket_name(verdict.ticket)
    suffix = {Kind.STRANDED: " (unpushed work)", Kind.UNREADABLE: " (remote unreadable)"}
    return name + suffix.get(verdict.kind, "")


def _held_names() -> tuple[str, ...]:
    return tuple(
        f"{shipping_hold.ticket_name(ticket)} ({held.reason})" for ticket, held in shipping_hold.held_tickets()
    )


def _placement_warnings() -> list[str]:
    rowless = tuple(shipping_hold.ticket_name(ticket) for ticket in rowless_author_tickets())
    held = _held_names()
    return [
        f"WARN  {len(names)} {label}: {', '.join(names)}."
        for label, names in (
            ("live ticket(s) have no worktree row", rowless),
            ("ticket(s) held after their review", held),
        )
        if names
    ]


def doctor_check(echo: Callable[[str], object] = typer.echo) -> bool:
    """FAIL once a ticket has sat idle without a reason past ``ALERT_AFTER``: the sweep is not reaching it."""
    healthy = _echo_idle_verdict(echo)
    try:
        warnings = _placement_warnings()
    except Exception as exc:
        logger.exception("Worktree-row scan failed")
        warnings = [f"WARN  Worktree-row scan UNVERIFIED: the tickets could not be read ({exc!r})."]
    for line in warnings:
        echo(line)
    return healthy


def _echo_idle_verdict(echo: Callable[[str], object]) -> bool:
    try:
        summary = idle_summary()
    except Exception as exc:
        logger.exception("Started-ticket scan failed")
        echo(f"WARN  Started-ticket scan UNVERIFIED: the tickets could not be read ({exc!r}).")
        return True
    if summary.alarming:
        echo(f"FAIL  {summary.describe()}. Run `t3 teatree started_tickets report` to see why.")
        return False
    if not summary.all_accounted_for:
        echo(f"WARN  {summary.describe()}.")
    return True
