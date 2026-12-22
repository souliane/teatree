"""A flagged ask nobody is working: found from tasks, branch heads, running pipelines and evidence, never from words."""

import datetime as dt
from dataclasses import dataclass

from django.utils import timezone

from teatree.core.models import OwnMrStatus, PullRequest, Ticket, Worktree
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.owner_asks import cards
from teatree.owner_asks.owner_ask_settings import stall_after_minutes
from teatree.utils import git
from teatree.utils.run import CommandFailedError


@dataclass(frozen=True, slots=True)
class Stall:
    ask: OwnerAsk
    last_activity_at: dt.datetime
    idle: dt.timedelta
    unreadable_checkouts: int

    @property
    def anchor(self) -> int:
        return int(self.last_activity_at.timestamp())

    @property
    def cause(self) -> str:
        unknown = f"; commit state unknown: {self.unreadable_checkouts} checkout(s) not readable"
        return f"no active task, progress evidence or commit{unknown if self.unreadable_checkouts else ''}"

    def describe(self) -> str:
        ticket = self.ask.ticket.issue_url if self.ask.ticket else "no ticket"
        return f"ask:{self.ask.pk} {ticket} idle {int(self.idle.total_seconds() // 60)}m: {self.cause}"


@dataclass(frozen=True, slots=True)
class BranchHeads:
    newest_commit_at: dt.datetime | None
    unreadable: int


def _head_commit_at(worktree: Worktree) -> dt.datetime | None:
    if not worktree.worktree_path:
        return None
    try:
        raw = git.run_strict(repo=worktree.worktree_path, args=["log", "-1", "--format=%ct", "HEAD"])
        return dt.datetime.fromtimestamp(int(raw), tz=dt.UTC)
    except (CommandFailedError, ValueError, OSError):
        return None


def _branch_heads(ticket: Ticket | None) -> BranchHeads:
    reads = [_head_commit_at(worktree) for worktree in (Worktree.objects.filter(ticket=ticket) if ticket else [])]
    return BranchHeads(max(filter(None, reads), default=None), sum(read is None for read in reads))


def _merge_request_pipeline_running(ask: OwnerAsk, now: dt.datetime) -> bool:
    urls = PullRequest.objects.live().filter(ticket_id=ask.ticket_id).values_list("url", flat=True)
    return OwnMrStatus.objects.pipeline_running(urls, now=now)


def stalled(now: dt.datetime | None = None) -> list[Stall]:
    now = now or timezone.now()
    window = dt.timedelta(minutes=stall_after_minutes())
    awaiting_the_owner = cards.ask_ids_awaiting_the_owner()
    found = []
    for ask in OwnerAsk.objects.flagged_and_unwaiting(now=now).select_related("ticket"):
        if (
            ask.pk in awaiting_the_owner
            or ask.has_active_work(queued_since=now - window)
            or _merge_request_pipeline_running(ask, now)
        ):
            continue
        heads = _branch_heads(ask.ticket)
        last_activity_at = max(filter(None, (ask.last_activity_at(), heads.newest_commit_at)))
        if now - last_activity_at >= window:
            found.append(Stall(ask, last_activity_at, now - last_activity_at, heads.unreadable))
    return found


def unattended(now: dt.datetime | None = None) -> list[OwnerAsk]:
    awaiting_the_owner = cards.ask_ids_awaiting_the_owner()
    return [ask for ask in OwnerAsk.objects.unattended(now=now) if ask.pk not in awaiting_the_owner]
