"""The recorded wait as the sweep reads it, and the one it records for a ticket it finds nothing to schedule for."""

import datetime as dt
import logging
import re
from dataclasses import dataclass

from django.db.models import Q
from django.utils import timezone

from teatree.core.backend_registry import get_backend_provider
from teatree.core.gates.issue_coverage import IssueUnreadableError, read_issue
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.blocked_step import RECOVERY_MARKER_PREFIX
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.ticket_e2e_heads import e2e_heads
from teatree.core.models.ticket_status import pr_open_hold
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.started_tickets.admin_answer import affirmative
from teatree.started_tickets.issue_ref import IssueRef
from teatree.utils.url_slug import project_slug_from_ref

SWEEP_SET_BY = "started-ticket-sweep"
#: The internal cards a held ticket's run and its recovery leave open: an admin's answer settles them.
HELD_CARD_PREFIXES = (RECOVERY_MARKER_PREFIX, "needs-input:")
_RELEASED = "released by an admin's answer"
_CARD_REFS = re.compile(r"\b(?:questions?|cards?)\s+((?:#?\d+(?:\s*(?:,|/|&|and)\s*)?)+)", re.IGNORECASE)
_ISSUE_REFS = re.compile(r"(?<![\w/.:-])([A-Za-z][\w.-]*(?:/[\w.-]+)*)#(\d+)\b")
_ISSUE_URLS = re.compile(r"https?://[^\s)>]+/-/(?:issues|work_items)/\d+")
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Wait:
    reason: str
    on_person: bool = False
    since: dt.datetime | None = None


def recorded(ticket: Ticket, now: dt.datetime) -> Wait | None:
    raw = ticket.active_wait(now)
    if not raw:
        return None
    since = ticket.wait_since(by=SWEEP_SET_BY) if "first_set_at" in raw else None
    return Wait(
        f"{raw['reason']}; waiting until {raw['until']}", on_person=raw.get("set_by") != SWEEP_SET_BY, since=since
    )


def hold_wait(ticket: Ticket) -> Wait | None:
    """A push or a merge request an overlay holds for an admin's answer is waiting on a person."""
    hold = pr_open_hold(ticket)
    return Wait(f"its push or merge request waits for {hold}", on_person=True) if hold else None


def lift(ticket: Ticket, why: str) -> None:
    ticket.record_wait(why, until=timezone.now(), set_by=SWEEP_SET_BY)


def _held_questions(ticket: Ticket) -> list[DeferredQuestion]:
    named = Q()
    for prefix in HELD_CARD_PREFIXES:
        named |= Q(dedupe_marker__startswith=f"{prefix}{ticket.pk}:")
    return list(DeferredQuestion.internal_pending().filter(named).order_by("pk"))


def held_since(ticket: Ticket) -> dt.datetime | None:
    """When the ticket's current hold began: its recorded wait, else the internal card its run or recovery left."""
    if (wait := ticket.active_wait()) is not None:
        try:
            return dt.datetime.fromisoformat(str(wait.get("set_at", "")))
        except ValueError:
            return None
    held = _held_questions(ticket)
    return held[0].created_at if held else None


def release_ticket_for_answer(ticket: Ticket) -> str:
    """An admin answered about *ticket*: lift its recorded wait and its parked recovery, settle the cards they left."""
    from teatree.started_tickets import parks

    released: list[str] = []
    if ticket.active_wait() is not None:
        lift(ticket, _RELEASED)
        released.append("lifted its recorded wait")
    if parked := parks.unpark(ticket, _RELEASED):
        released.append(f"released its parked recovery ({', '.join(parked)})")
    for row in _held_questions(ticket):
        row.mark_stale(_RELEASED, resolver_id=SWEEP_SET_BY)
        released.append(f"settled internal card #{row.pk}")
    return "; ".join(released)


def drop_met_wait(ticket: Ticket) -> str:
    """Lift a wait on a person once every issue it names closed, and every card it names was answered yes, after it."""
    raw = ticket.active_wait()
    if not raw or raw.get("set_by") == SWEEP_SET_BY or (set_at := held_since(ticket)) is None:
        return ""
    cards = sorted({int(n) for refs in _CARD_REFS.findall(raw["reason"]) for n in re.findall(r"\d+", refs)})
    issues = _named_issues(ticket, raw["reason"])
    if issues is None or not (cards or issues):
        return ""
    if not all(_card_settled_after(pk, set_at) for pk in cards):
        return ""
    if not all(issue_closed_after(ticket, url, set_at) for url in issues):
        return ""
    lift(ticket, "what it waited for is settled")
    return f"lifted the recorded wait: its cards {cards} and issues {issues} are settled"


def _named_issues(ticket: Ticket, reason: str) -> list[str] | None:
    """The web links of the issues *reason* names besides the ticket's own; ``None`` when one cannot be resolved."""
    own = IssueRef.of(ticket)
    urls = set(_ISSUE_URLS.findall(reason))
    for project, number in _ISSUE_REFS.findall(reason):
        if (url := _issue_url(ticket, project, number)) is None:
            logger.warning("Ticket %s's wait names %s#%s, which no known project resolves", ticket.pk, project, number)
            return None
        urls.add(url)
    if own is not None:
        urls = {url for url in urls if not (url.endswith(f"/{own.number}") and project_slug_from_ref(url) == own.slug)}
    return sorted(urls)


def _issue_url(ticket: Ticket, project: str, number: str) -> str | None:
    own = IssueRef.of(ticket)
    if own is None:
        return None
    if "/" in project:
        return f"https://{own.host}/{project}/-/issues/{number}"
    known = [own.slug, *PullRequest.objects.values_list("repo", flat=True).distinct()]
    known += [
        project_slug_from_ref(url)
        for url in Ticket.objects.filter(issue_url__contains=f"/{project}/-/").values_list("issue_url", flat=True)[:1]
    ]
    slug = next((slug for slug in known if slug and slug.rsplit("/", 1)[-1] == project), "")
    return f"https://{own.host}/{slug}/-/issues/{number}" if slug else None


def _card_settled_after(pk: int, set_at: dt.datetime) -> bool:
    row = DeferredQuestion.objects.filter(pk=pk).first()
    return row is not None and affirmative(row) and row.answered_at is not None and row.answered_at > set_at


def issue_closed_after(ticket: Ticket, url: str, since: dt.datetime) -> bool:
    """The one read every release of a wait or a park on a named issue makes: closed, and only after the hold began."""
    host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), url)
    if host is None:
        logger.warning("Ticket %s's hold names %s, which no code host reads; the hold stays", ticket.pk, url)
        return False
    try:
        read = read_issue(host, url)
    except IssueUnreadableError:
        logger.warning("Ticket %s's hold names %s, which came back unreadable; the hold stays", ticket.pk, url)
        return False
    except Exception:
        logger.exception("Ticket %s's hold names %s, which could not be read; the hold stays", ticket.pk, url)
        return False
    closed = read.payload.get("closed_at") if isinstance(read.payload, dict) else None
    try:
        return not read.is_open and dt.datetime.fromisoformat(str(closed)) > since
    except ValueError:
        return False


def unexplained_since(ticket: Ticket, last: dt.datetime | None, now: dt.datetime) -> dt.datetime | None:
    """A ticket was explained until its recorded wait lapsed, so its idle age counts from the lapse."""
    lapsed = ticket.wait_until()
    return max(last, lapsed) if last is not None and lapsed is not None and lapsed <= now else last


def _record_wait_once(ticket: Ticket, reason: str, *, until: dt.datetime) -> str:
    """Record *reason* as the sweep's wait, once per task: a second pass leaves the ticket for the check."""
    if _waited_once(ticket):
        return f"{reason}; the sweep waited once already, so the check reports the ticket"
    ticket.record_wait(reason, until=until, set_by=SWEEP_SET_BY)
    return f"{reason}; read again after {until:%Y-%m-%d %H:%M} UTC"


def renew_wait(ticket: Ticket, reason: str, *, until: dt.datetime) -> str:
    """Record *reason* as the sweep's wait and renew it at each lapse: one read per window, never one per tick.

    A ticket that waited before carries when its run of waits began, so the check names it for that age.
    """
    since = ticket.wait_since(by=SWEEP_SET_BY) if _waited_once(ticket) else None
    ticket.record_wait(reason, until=until, set_by=SWEEP_SET_BY, since=since)
    named = "; the check reports it, since it waited before" if since is not None else ""
    return f"{reason}; read again after {until:%Y-%m-%d %H:%M} UTC{named}"


def record_nothing_owed(ticket: Ticket, phase: str, *, until: dt.datetime) -> str:
    """Record why the sweep minted nothing, so it reads the ticket again only once *until* passes."""
    return _record_wait_once(ticket, f"nothing scheduled: {_nothing_owed(ticket, phase)}", until=until)


def _waited_once(ticket: Ticket) -> bool:
    set_at = ticket.wait_set_at(by=SWEEP_SET_BY)
    return set_at is not None and not ticket.tasks.filter(created_at__gt=set_at).exists()


def _nothing_owed(ticket: Ticket, phase: str) -> str:
    heads = e2e_heads(ticket) if ticket.role == Ticket.Role.AUTHOR else ()
    head = heads[0][:12] if heads else ""
    if head and (ran := ticket.e2e_task_at(head, failed_counts=False)) is not None:
        return (
            f"e2e task {ran.pk} ran at head {head} and no e2e run is recorded there, so no further e2e and no "
            "self-review is minted until the head moves or an e2e run or bypass is recorded"
        )
    return f"no {phase} run is owed"
