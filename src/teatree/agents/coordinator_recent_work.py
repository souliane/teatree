"""The pull requests the owner's words most likely name, read by code before every coordinating turn.

A model matches a keyword in whatever list it sees, so code lists the open pull requests and the latest merged
ones, newest first, with their titles: a subject the owner names is resolved against the recent fleet
and never against a lone keyword hit. A read that fails is stated, never shown as an empty list.

A merge time is the ticket's merge transition when it has one. A pull request settled from the forge has none, so
its best time is the ticket's latest transition, then the review request, then the verified creation; a row with
none of them is still listed and says so, never dropped below the dated ones.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, models
from django.db.models import F, OuterRef, Subquery
from django.db.models.functions import Coalesce

from teatree.agents.data_fence import clean_line, data_rule, fenced
from teatree.config import clone_root
from teatree.core.modelkit.ticket_card_title import recorded_pr_title, shown_ticket_title
from teatree.core.models import PullRequest, Ticket, TicketTransition
from teatree.core.overlay_loader import get_overlay
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.git_sha import is_full_git_sha
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.run import TimeoutExpired

MAX_OPEN_PULL_REQUESTS = 15
MAX_MERGED_PULL_REQUESTS = 10
MAX_UNDATED_MERGED_PULL_REQUESTS = 3
MAX_TITLE_CHARS = 100
MAX_MAIN_REPOS = 3
MAIN_READ_TIMEOUT_SECONDS = 10.0

_LABEL = "RECENT PULL REQUESTS"
_OPEN_STATES = (PullRequest.State.OPEN, PullRequest.State.REVIEW_REQUESTED, PullRequest.State.APPROVED)

REFERENT_RULE_LINES: tuple[str, ...] = (
    "",
    "A subject the admin names ('the coordinator', 'webhooks', 'the deploy thing') means the most recently active",
    "matching pull request or ticket in the lists above, which are newest first. If two are plausible, answer for the",
    "top two and name both. Never answer from an older merged ticket when a newer pull request or ticket matches.",
)


def recent_pull_request_lines(overlay: str) -> tuple[str, ...]:
    """The open pull requests, then the latest merged ones, each newest first, as brief lines."""
    try:
        rows = _with_best_time(PullRequest.objects.with_flow_stamps().select_related("ticket"))
        if overlay:
            rows = rows.filter(ticket__overlay=overlay)
        open_rows = rows.filter(state__in=_OPEN_STATES)
        opened = list(open_rows.order_by(F("activity_at").desc(nulls_last=True), "-pk")[:MAX_OPEN_PULL_REQUESTS])
        merged = _merged(rows.filter(state=PullRequest.State.MERGED))
        described = [
            *_section("Open", [_open_line(pr) for pr in opened], more=open_rows.count() - len(opened)),
            *_section("Merged, latest first", [_merged_line(pr) for pr in merged.rows], more=merged.undated_unlisted),
        ]
    except DatabaseError as exc:
        return (f"Recent pull requests: read failed: {type(exc).__name__}: {exc}",)
    repos = (*(pr.repo for pr in (*merged.rows, *opened)), *_overlay_repos(overlay))
    if not described:
        return ("Recent pull requests: none (read ok)", *main_head_lines(repos))
    return (
        "Recent pull requests (read by code; resolve a subject the owner names against these before any ticket):",
        fenced(_LABEL, "\n".join(described)),
        data_rule(_LABEL),
        *main_head_lines(repos),
    )


def _overlay_repos(overlay: str) -> tuple[str, ...]:
    """The repositories the overlay works in, so the header names where main is even when no pull request is listed."""
    try:
        return tuple(get_overlay(overlay or None).get_repos())
    except (ImproperlyConfigured, NotImplementedError):
        return ()


def main_head_lines(repos: Iterable[str]) -> tuple[str, ...]:
    """Where origin's main is now for each repo (the first few), asked of the remote itself, never a local ref."""
    lines = [_main_head_line(repo) for repo in list(dict.fromkeys(repos))[:MAX_MAIN_REPOS]]
    return ("Where main is now (read by code from origin, not from a local copy):", *lines) if lines else ()


def _main_head_line(repo: str) -> str:
    name = clean_line(repo, MAX_TITLE_CHARS)
    clone = find_clone_path(clone_root(), repo)
    if clone is None:
        return f"origin/main {name}: read failed: no clone of it on this host"
    try:
        listing = run_with_status(
            repo=str(clone),
            args=["ls-remote", "origin", "refs/heads/main"],
            env=git_env_non_interactive(),
            timeout=MAIN_READ_TIMEOUT_SECONDS,
        )
    except (TimeoutExpired, OSError) as exc:
        return f"origin/main {name}: read failed: {type(exc).__name__}"
    sha = listing.stdout.split("\t", 1)[0].strip()
    if listing.returncode or not is_full_git_sha(sha):
        return f"origin/main {name}: read failed: {clean_line(listing.stderr, 160) or 'origin has no main branch'}"
    return f"origin/main {name} {sha[:12]}"


def listed_ticket_title(ticket: Ticket) -> str:
    return shown_ticket_title(ticket.card_description, ticket.extra) or "(no title)"


@dataclass(frozen=True, slots=True)
class _Merged:
    rows: list[PullRequest]
    undated_unlisted: int


def _with_best_time(rows: "models.QuerySet[PullRequest]") -> "models.QuerySet[PullRequest]":
    last_edge = (
        TicketTransition.objects.filter(ticket_id=OuterRef("ticket_id"))
        .order_by("-created_at", "-pk")
        .values("created_at")[:1]
    )
    kind = models.DateTimeField()
    activity = Coalesce(Subquery(last_edge), F("review_requested_at"), F("create_verified_at"), output_field=kind)
    return rows.annotate(activity_at=activity, best_time=Coalesce(F("flow_merged_at"), activity, output_field=kind))


def _merged(rows: "models.QuerySet[PullRequest]") -> _Merged:
    undated = rows.filter(best_time__isnull=True)
    undated_total = undated.count()
    undated_listed = list(undated.order_by("-pk")[:MAX_UNDATED_MERGED_PULL_REQUESTS])
    dated = rows.filter(best_time__isnull=False).order_by("-best_time", "-pk")
    dated_listed = list(dated[: MAX_MERGED_PULL_REQUESTS - len(undated_listed)])
    return _Merged([*dated_listed, *undated_listed], undated_total - len(undated_listed))


def _section(heading: str, lines: list[str], *, more: int) -> list[str]:
    if not lines:
        return []
    kind = "open" if heading == "Open" else "merged without a recorded time"
    extra = [f"  {more} more {kind} pull requests not listed"] if more > 0 else []
    return [f"{heading}:", *(f"  {line}" for line in lines), *extra]


def _open_line(pr: PullRequest) -> str:
    return " | ".join((_name(pr), _title(pr), str(pr.state), f"ticket {pr.ticket_id}"))


def _merged_line(pr: PullRequest) -> str:
    merged_at = getattr(pr, "flow_merged_at", None)
    best = getattr(pr, "best_time", None)
    if merged_at:
        when = f"merged {merged_at.isoformat(timespec='minutes')}"
    elif best:
        when = f"last activity {best.isoformat(timespec='minutes')} (merge time not recorded)"
    else:
        when = "merged (time not recorded)"
    return " | ".join((_name(pr), _title(pr), when, f"ticket {pr.ticket_id}"))


def _name(pr: PullRequest) -> str:
    return f"PR {clean_line(pr.repo, MAX_TITLE_CHARS)}#{clean_line(str(pr.iid), 20)}"


def _title(pr: PullRequest) -> str:
    recorded = recorded_pr_title(pr.ticket.extra, pr.url)
    return clean_line(recorded or listed_ticket_title(pr.ticket), MAX_TITLE_CHARS)
