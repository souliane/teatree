"""Repair the stalled open PRs a tick lists: one repair per stall, or a recorded unresolved action."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

from teatree.core.merge.head_overlap import overlaps_remembered
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.red_mr_fix_attempt import RedMrFixAttempt
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.review.pr_inventory import OpenPrRow
from teatree.core.review.pr_next_action import FIX_CI
from teatree.loop.fix_dispatch import fix_head_refusal
from teatree.loop.own_mr_fix_rounds import fix_brief, start_fix_round

_IN_FLIGHT = (Task.Status.PENDING, Task.Status.CLAIMED)
_MARKER_PREFIX = "pr-stall:"


def stall_marker(url: str, cause: str) -> str:
    """One unresolved question per PR and cause, hashed so that any URL fits the marker column."""
    return _MARKER_PREFIX + hashlib.sha256(f"{url}\n{cause}".encode()).hexdigest()[:40]


@dataclass(frozen=True, slots=True)
class StallRepair:
    ref: str
    cause: str
    action: str


def repair_stalled_prs(rows: Sequence[OpenPrRow]) -> list[StallRepair]:
    stalled = [row for row in rows if row.stall]
    owners = {
        pr.url: pr.ticket for pr in PullRequest.objects.delivered(row.url for row in stalled).select_related("ticket")
    }
    with overlaps_remembered():
        return [StallRepair(row.ref, row.stall, _repair(row, owners.get(row.url))) for row in stalled]


def _not_ready(row: OpenPrRow, ticket: Ticket) -> str | None:
    if (running := ticket.tasks.filter(status__in=_IN_FLIGHT).order_by("pk").first()) is not None:
        return f"in flight: TODO-{running.pk} {running.phase}"
    if not row.head_sha:
        _record_unresolved(row, "head SHA is unknown")
        return "unresolved: head SHA is unknown"
    return None


def _repair(row: OpenPrRow, ticket: Ticket | None) -> str:
    if ticket is None:
        return "unresolved: no author ticket owns this PR"
    if (blocked := _not_ready(row, ticket)) is not None:
        return blocked
    kind = _fix_kind(row)
    payload = {**_fix_payload(row, kind), "overlay": ticket.overlay}
    if refusal := fix_head_refusal(payload, row.url):
        return f"waits: {refusal}"
    started = start_fix_round(ticket, payload, brief=lambda: _reason(row, kind))
    if started.unresolved:
        _record_unresolved(row, started.refusal)
        return f"unresolved: {started.refusal}"
    return started.refusal if started.task is None else f"queued TODO-{started.task.pk} {started.task.phase}"


def _reason(row: OpenPrRow, kind: RedMrFixAttempt.Kind) -> str:
    stalled = f"Repair the stalled PR {row.ref}, open for {row.age}: {row.stall}."
    return (
        f"{fix_brief(_fix_payload(row, kind), row.url)}\n{stalled}" if kind == RedMrFixAttempt.Kind.CI_RED else stalled
    )


def _fix_payload(row: OpenPrRow, kind: RedMrFixAttempt.Kind) -> dict[str, object]:
    return {"fix_kind": kind.value, "pr_url": row.url, "head_sha": row.head_sha}


def _fix_kind(row: OpenPrRow) -> RedMrFixAttempt.Kind:
    if row.stall == FIX_CI:
        return RedMrFixAttempt.Kind.CI_RED
    if row.decision == "flag_conflict":
        return RedMrFixAttempt.Kind.MERGE_CONFLICT
    return RedMrFixAttempt.Kind.REVIEW_FINDINGS


def _record_unresolved(row: OpenPrRow, refusal: str) -> None:
    DeferredQuestion.record(
        f"PR {row.ref} is stalled ({row.stall}) and no safe automatic repair applies: {refusal} How should it proceed?",
        dedupe_marker=stall_marker(row.url, row.stall),
    )
