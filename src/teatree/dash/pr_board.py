"""Open pull requests grouped by the next actor and action."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.db.models.functions import JSONObject
from django.utils import timezone
from django.utils.text import slugify

from teatree.core.modelkit.due_date import due_now_urls
from teatree.core.modelkit.phase_words import phase_words
from teatree.core.modelkit.ticket_card_title import TITLE_KEYS, shown_ticket_title
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.overlay_loader import OverlayConfigResolver, get_overlay
from teatree.core.push.onto_approved_head import approved_head_lines
from teatree.core.review.mr_outcome import MR_OUTCOME_KEY, attempt_summary
from teatree.core.review.pr_inventory import (
    PrInventoryEntry,
    elapsed_label,
    merged_entries,
    own_work,
    parse_time,
    read_inventory,
)
from teatree.core.review.pr_next_action import (
    APPROVED,
    CARD_TEXT_LIMIT,
    GROUPS,
    UNKNOWN,
    PrActionFacts,
    PrNextAction,
    decide,
)
from teatree.core.review.review_channel import reminder_schedule
from teatree.dash.pr_board_reads import TICKET_FIELDS, active_tasks, owner_questions, review_posts, ticket_state
from teatree.dash.selectors import BOARD_PAGE_SIZE, clamped_page, last_failure_by_ticket
from teatree.dash.task_actions import EnqueueButton, board_enqueue_buttons

_ACTIVE_PR_STATES = (PullRequest.State.OPEN, PullRequest.State.REVIEW_REQUESTED, PullRequest.State.APPROVED)
_STALE_INVENTORY_AFTER = timedelta(minutes=30)
#: Who acts next, as the card says it; what waits for the reader stands under "Needs you" already.
_ACTOR_WORDS = {"You": "", "Factory": "TeaTree", "Reviewer": "A colleague"}
_PASSED, _RUNNING, _FAILED = (
    {"word": "Checks pass", "tone": "ok"},
    {"word": "Checks run", "tone": "info"},
    {"word": "Checks fail", "tone": "danger"},
)
_CHECK_BADGES: dict[str, dict[str, str]] = {
    **dict.fromkeys(("green", "success", "passed"), _PASSED),
    **dict.fromkeys(("pending", "running"), _RUNNING),
    **dict.fromkeys(("red", "failed", "failure", "error", "canceled", "cancelled"), _FAILED),
}
_PR_ROW_FIELDS = ("url", "overlay", "repo", "iid", "state", "create_verified_at")


@dataclass(frozen=True, slots=True)
class PrBoardCard:
    dom_id: str
    url: str
    link_url: str
    title: str
    ref: str
    author: str
    age: str
    created_at: datetime | None
    ci: str
    approvals: str
    threads: str
    last_activity: str
    next_actor: str
    next_action: str
    group: str
    ticket_id: int | None
    draft: bool
    review_link: str
    review_age: str
    review_reasks: int
    review_due: str
    work_agent: str
    work_since: str
    last_result: str
    enqueue_buttons: tuple[EnqueueButton, ...]

    @property
    def subtitle(self) -> str:
        return self.ref if self.age == UNKNOWN else f"{self.ref} · open for {self.age}"

    @property
    def facts(self) -> tuple[tuple[str, str], ...]:
        """What the card's fold shows; what decides the next step is said above it, in badges and one sentence."""
        return tuple(
            (label, value)
            for label, value in (
                ("Opened by", self.author),
                ("Approvals", self.approvals),
                ("Review comments", self.threads),
                ("Last activity", self.last_activity if self.last_activity == UNKNOWN else f"{self.last_activity} ago"),
                ("Agent", f"{self.work_agent}, for {self.work_since}" if self.work_agent else ""),
                ("Last result", self.last_result),
            )
            if value
        )

    @property
    def next_step(self) -> str:
        who = _ACTOR_WORDS.get(self.next_actor, self.next_actor)
        return f"{who}: {self.next_action}" if who else self.next_action

    @property
    def needs_you(self) -> bool:
        return self.group == GROUPS[0]

    @property
    def badges(self) -> tuple[dict[str, str], ...]:
        checks = _CHECK_BADGES.get(self.ci.lower(), {"word": "Checks not read"})
        approved = ({"word": "Approved", "tone": "ok"},) if self.approvals.lower().startswith(APPROVED) else ()
        return (*(({"word": "Draft"},) if self.draft else ()), checks, *approved)


@dataclass(frozen=True, slots=True)
class PrBoardGroup:
    name: str
    cards: tuple[PrBoardCard, ...]
    total_count: int | None = None
    page: int = 0
    next_url: str = ""
    prev_url: str = ""

    @property
    def key(self) -> str:
        return _group_key(self.name)

    @property
    def count(self) -> int:
        return self.total_count if self.total_count is not None else len(self.cards)

    @property
    def page_size(self) -> int:
        return BOARD_PAGE_SIZE

    @property
    def has_next_page(self) -> bool:
        return (self.page + 1) * BOARD_PAGE_SIZE < self.count


def _group_key(name: str) -> str:
    return slugify(name)


@dataclass(frozen=True, slots=True)
class PrBoard:
    groups: tuple[PrBoardGroup, ...]
    total: int
    inventory_warning: str

    @property
    def headline(self) -> str:
        """The page's finding: how many open pull requests wait for the reader."""
        waiting = next((group.count for group in self.groups if group.name == GROUPS[0]), 0)
        if not self.total:
            return "No open pull request"
        are_open = f"{self.total} open pull request{'s' if self.total > 1 else ''}"
        if not waiting:
            return f"{are_open}, none needs you"
        return f"{waiting} of {are_open} need{'s' if waiting == 1 else ''} you"


def _web_link(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    else:
        return value if parsed.scheme in {"http", "https"} and parsed.hostname else ""


@dataclass(frozen=True, slots=True)
class PrObservation:
    entries: dict[str, PrInventoryEntry]
    watched: dict[str, tuple[datetime, frozenset[str]]]
    verified_urls: set[str]
    warning: str


def _inventory(now: datetime) -> PrObservation:
    read_errors: list[str] = []
    try:
        snapshots = read_inventory(errors=read_errors, active_overlays=OverlayConfigResolver.all_names())
    except (OSError, ValueError) as exc:
        return PrObservation({}, {}, set(), f"The list of open pull requests could not be read: {exc}")
    if not snapshots:
        return PrObservation(
            {}, {}, set(), "GitHub or GitLab was not asked yet. These are the pull requests TeaTree opened itself."
        )
    fresh = [
        snapshot for snapshot in snapshots if snapshot.verified and now - snapshot.observed_at <= _STALE_INVENTORY_AFTER
    ]
    stale = [snapshot for snapshot in snapshots if snapshot.verified and snapshot not in fresh]
    unknown = [snapshot for snapshot in snapshots if not snapshot.verified]
    verified = merged_entries(fresh)
    watched = {
        snapshot.overlay: (
            snapshot.observed_at,
            frozenset(
                repo.casefold() for repo in (snapshot.watched_repos or (entry.repo for entry in snapshot.entries))
            ),
        )
        for snapshot in fresh
    }
    warnings = []
    if read_errors:
        warnings.append(f"{len(read_errors)} source(s) could not be read, so pull requests may be missing here.")
    if stale:
        names = ", ".join(sorted(item.overlay for item in stale))
        warnings.append(f"This list may be out of date: the last look was more than half an hour ago ({names}).")
    if unknown:
        names = ", ".join(sorted(item.overlay for item in unknown))
        warnings.append(f"This list may be incomplete: the last look did not finish ({names}).")
    return PrObservation({**merged_entries((*stale, *unknown)), **verified}, watched, set(verified), " ".join(warnings))


@dataclass(slots=True)
class PrBoardSources:
    now: datetime
    urls: set[str]
    observed: dict[str, PrInventoryEntry]
    verified_urls: set[str]
    rows_by_url: dict[str, PullRequest]
    tickets_by_issue_url: dict[str, Ticket]
    tasks: dict[int, Task]
    queued: dict[int, dict[str, int]]
    failures: dict[int, tuple[str, str]]
    review_posts: dict[str, ReviewRequestPost]
    questions_by_url: dict[str, str]
    questions_by_ticket: dict[int, str]
    warning: str


def _visible_pr_urls(
    observed: dict[str, PrInventoryEntry],
    watched: dict[str, tuple[datetime, frozenset[str]]],
    rows_by_url: dict[str, PullRequest],
) -> set[str]:
    """Own observed PRs, plus every recorded row no fresh verified sweep that watched its repository can contradict."""
    urls = set(own_work(observed))
    for row in rows_by_url.values():
        observation = watched.get(row.overlay)
        seen_at = observation[0] if observation and row.repo.casefold() in observation[1] else None
        newer_than_snapshot = (
            seen_at is not None and row.create_verified_at is not None and row.create_verified_at > seen_at
        )
        if seen_at is None or newer_than_snapshot:
            urls.add(row.url)
    return urls


def _collect_sources() -> PrBoardSources:
    now = timezone.now()
    observation = _inventory(now)
    rows_by_url = {
        row.url: row
        for row in PullRequest.objects.filter(state__in=_ACTIVE_PR_STATES)
        .select_related("ticket")
        .only(*_PR_ROW_FIELDS, *(f"ticket__{field}" for field in TICKET_FIELDS))
        .annotate(title_facts=JSONObject(**{key: f"ticket__extra__{key}" for key in TITLE_KEYS}))
    }
    urls = _visible_pr_urls(observation.entries, observation.watched, rows_by_url)
    by_issue_url, ticket_ids = ticket_state(urls, rows_by_url)
    tasks, queued = active_tasks(ticket_ids)
    questions_by_url, questions_by_ticket = owner_questions(urls, ticket_ids)
    return PrBoardSources(
        now,
        urls,
        observation.entries,
        observation.verified_urls,
        rows_by_url,
        by_issue_url,
        tasks,
        queued,
        last_failure_by_ticket(list(ticket_ids)) if ticket_ids else {},
        review_posts(urls),
        questions_by_url,
        questions_by_ticket,
        observation.warning,
    )


def _card_identity(entry: PrInventoryEntry | None, row: PullRequest | None, ticket: Ticket | None) -> tuple[str, str]:
    repo = entry.repo if entry is not None else row.repo if row is not None else ""
    iid = entry.iid if entry is not None else row.iid if row is not None else "?"
    ref = f"{repo}!{iid}"
    if entry is not None:
        return entry.title or ref, ref
    if row is None or ticket is None:
        return ref, ref
    return shown_ticket_title(ticket.card_description, vars(row).get("title_facts"), url=row.url) or ref, ref


def _review_dues(posts: list[ReviewRequestPost]) -> dict[str, str]:
    peers_by_url = ReviewRequestPost.objects.open_threads(posts)
    expedited = due_now_urls(peer.mr_url for peers in peers_by_url.values() for peer in peers)
    return {post.mr_url: _review_due(post, peers_by_url[post.mr_url], expedited) for post in posts}


def _review_due(post: ReviewRequestPost, peers: tuple[ReviewRequestPost, ...], expedited: frozenset[str]) -> str:
    if not peers:
        return "unknown"
    try:
        overlay = get_overlay(post.overlay or None)
    except ImproperlyConfigured:
        return "unknown"
    schedule = reminder_schedule(peers, repo_owner=overlay.repo_owner_for_slug, expedited=expedited)
    due = schedule.due_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"none, owner question due {due}" if schedule.exhausted else due


def _last_results(task_ids: list[int]) -> dict[int, str]:
    """Each task's latest attempt summarised, reading only the result keys the summary shows."""
    rows = (
        TaskAttempt.objects.effective()
        .latest_of_tasks(task_ids)
        .values_list("task_id", "outcome", "result__summary", f"result__{MR_OUTCOME_KEY}")
    )
    return {
        task_id: attempt_summary({"summary": summary, MR_OUTCOME_KEY: outcome_record})[:CARD_TEXT_LIMIT]
        or str(outcome or "in progress")
        for task_id, outcome, summary, outcome_record in rows
    }


@dataclass(frozen=True, slots=True)
class _LastResults:
    """Each shown task's latest attempt, and the verdict a push met on each shown merge request's held head."""

    of_tasks: dict[int, str]
    held_heads: dict[str, str]


@dataclass(frozen=True, slots=True)
class _Subject:
    url: str
    entry: PrInventoryEntry | None
    row: PullRequest | None
    ticket: Ticket | None
    post: ReviewRequestPost | None
    task: Task | None

    @property
    def doing(self) -> str:
        """What an agent does for it now, or waits to do; empty with no task."""
        if self.task is None:
            return ""
        doing = phase_words(self.task.phase)
        return f"{doing} (waits for a free agent)" if self.task.status == Task.Status.PENDING else doing

    @property
    def repo(self) -> str:
        return self.entry.repo if self.entry else self.row.repo if self.row else ""


def _subject(url: str, sources: PrBoardSources) -> _Subject:
    entry = sources.observed.get(url)
    row = sources.rows_by_url.get(url)
    ticket = row.ticket if row is not None else sources.tickets_by_issue_url.get(url)
    return _Subject(
        url=url,
        entry=entry,
        row=row,
        ticket=ticket,
        post=sources.review_posts.get(url),
        task=sources.tasks.get(ticket.pk) if ticket is not None else None,
    )


def _facts(subject: _Subject, sources: PrBoardSources) -> PrActionFacts:
    entry, ticket = subject.entry, subject.ticket
    if entry is not None:
        ci, approvals, threads, threads_blocking = (
            entry.ci,
            entry.approvals,
            entry.threads,
            entry.decision == "my_pr.findings_to_fix",
        )
    else:
        ci, approvals, threads, threads_blocking = UNKNOWN, UNKNOWN, UNKNOWN, False
    return PrActionFacts(
        entry=entry,
        working=subject.doing,
        failure=sources.failures.get(ticket.pk, ("", ""))[0] if ticket is not None else "",
        review_requested=subject.post is not None
        or (subject.row is not None and subject.row.state == PullRequest.State.REVIEW_REQUESTED),
        question=(
            sources.questions_by_url.get(subject.url, "")
            or sources.questions_by_ticket.get(ticket.pk if ticket else -1, "")
        ),
        ci=ci,
        approvals=approvals,
        threads=threads,
        threads_blocking=threads_blocking,
        draft=entry.draft if entry is not None else False,
        verified=subject.url in sources.verified_urls,
    )


def _review_link(subject: _Subject) -> str:
    post = subject.post
    slack = (
        f"https://app.slack.com/archives/{post.slack_channel_id}/p{post.slack_thread_ts.replace('.', '')}"
        if post and post.slack_channel_id and post.slack_thread_ts
        else ""
    )
    return _web_link(slack)


@dataclass(frozen=True, slots=True)
class _Placed:
    subject: _Subject
    facts: PrActionFacts
    outcome: PrNextAction
    created: datetime | None
    title: str
    ref: str


def _place(url: str, sources: PrBoardSources) -> _Placed:
    subject = _subject(url, sources)
    entry, row = subject.entry, subject.row
    facts = _facts(subject, sources)
    created = parse_time(entry.created_at if entry is not None else row.create_verified_at if row is not None else None)
    title, ref = _card_identity(entry, row, subject.ticket)
    return _Placed(subject, facts, decide(facts), created, title, ref)


def _card(
    placed: _Placed, sources: PrBoardSources, review_dues: dict[str, str], last_results: _LastResults
) -> PrBoardCard:
    subject, facts, outcome, created = placed.subject, placed.facts, placed.outcome, placed.created
    url, entry, ticket, post, task = subject.url, subject.entry, subject.ticket, subject.post, subject.task
    updated = entry.updated_at if entry is not None else None
    return PrBoardCard(
        dom_id=sha256(url.encode()).hexdigest()[:16],
        url=url,
        link_url=_web_link(url),
        title=placed.title,
        ref=placed.ref,
        author=entry.author if entry is not None else "",
        age=elapsed_label(created, sources.now),
        created_at=created,
        ci=facts.ci,
        approvals=(entry.approvals_display if entry is not None else "") or facts.approvals,
        threads=facts.threads,
        last_activity=elapsed_label(updated if isinstance(updated, (str, datetime)) else None, sources.now),
        next_actor=outcome.actor,
        next_action=outcome.text,
        group=outcome.group,
        ticket_id=ticket.pk if ticket is not None else None,
        draft=facts.draft,
        review_link=_review_link(subject),
        review_age=elapsed_label(post.created_at, sources.now) if post else UNKNOWN,
        review_reasks=post.nag_count if post else 0,
        review_due=review_dues.get(post.mr_url, UNKNOWN) if post else UNKNOWN,
        work_agent=(task.claimed_by or "queued") if task else "",
        work_since=elapsed_label(task.claimed_at or task.created_at, sources.now) if task else "",
        last_result=last_results.held_heads.get(url, "")[:CARD_TEXT_LIMIT]
        or (last_results.of_tasks.get(task.pk, "none") if task else ""),
        enqueue_buttons=board_enqueue_buttons(sources.queued.get(ticket.pk, {}), ticket=ticket) if ticket else (),
    )


def build_pr_board(pages: Mapping[str, int] | None = None) -> PrBoard:
    """Every open PR placed in its group; only each group's requested page of cards is built and rendered."""
    sources = _collect_sources()
    placed: dict[str, list[_Placed]] = {name: [] for name in GROUPS}
    for url in sources.urls:
        row = _place(url, sources)
        placed[row.outcome.group].append(row)
    windows: dict[str, tuple[int, list[_Placed]]] = {}
    for name, rows in placed.items():
        page = clamped_page((pages or {}).get(_group_key(name), 0), len(rows))
        start = page * BOARD_PAGE_SIZE
        ordered = sorted(rows, key=lambda row: (row.created or datetime.max.replace(tzinfo=UTC), row.ref))
        windows[name] = (page, ordered[start : start + BOARD_PAGE_SIZE])
    shown = [row.subject for _page, rows in windows.values() for row in rows]
    posts = [subject.post for subject in shown if subject.post is not None]
    review_dues = _review_dues(posts) if posts else {}
    tasks = [subject.task.pk for subject in shown if subject.task is not None]
    tickets = [subject.ticket.pk for subject in shown if subject.ticket is not None]
    last_results = _LastResults(
        of_tasks=_last_results(tasks) if tasks else {}, held_heads=approved_head_lines(tickets) if tickets else {}
    )
    groups = tuple(
        PrBoardGroup(
            name=name,
            cards=tuple(_card(row, sources, review_dues, last_results) for row in rows),
            total_count=len(placed[name]),
            page=page,
        )
        for name, (page, rows) in windows.items()
    )
    return PrBoard(groups=groups, total=len(sources.urls), inventory_warning=sources.warning)
