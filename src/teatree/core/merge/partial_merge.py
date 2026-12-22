"""Settlement of a merged pull request against its ticket's forge issue.

The keystone post hook, the board's rules A and B and the clear backfill all ask
:func:`blocks_settlement` whether the merge may move the ticket to ``merged``. It holds the
ticket out of ``merged`` and queues the planning for what the merge left open when the body
declares a remainder or does not echo an acceptance item of the issue as delivered. An issue-linked ticket
also needs a pull request that links its issue; one that only mentions an open issue listing no acceptance item
settles on a closing relation or on verified default-branch delivery alone. :func:`completion_refusal` checks the
forge's closing relations for a merged request that supports a ``completed`` issue close.
"""

import logging
import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from django.db import transaction
from django_fsm import TransitionNotAllowed

from teatree.core.backend_protocols import RelatedRequestReader
from teatree.core.gates.issue_coverage import (
    IssueRead,
    IssueUnreadableError,
    holds_on_issue,
    plain,
    read_issue,
    unechoed,
)
from teatree.core.gates.merge_evidence_gate import audit_pr_ref, landed_audits
from teatree.core.intake.default_branch_delivery import DeliveryConfigurationError, delivered_on_default_branch
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.forge_merge_record import ForgeMerge
from teatree.core.merge.host_kind import resolve_host_kind
from teatree.core.merge.last_merged_pr import LastMergedPr
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.models import MergeClear, PullRequest, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.repo_expansion import PartialMergeRemainder
from teatree.core.models.ticket_ledger import stamp_reopened_over, was_reopened_over
from teatree.utils.close_keywords import closes_issue_url, names_issue
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from collections.abc import Iterator

    from teatree.core.backend_protocols import CodeHostBackend


logger = logging.getLogger(__name__)

_ISSUE_REF = r"(?P<ref>(?:[\w./-]+)?#\d+|https?://\S+/(?:issues|work_items)/\d+)"
_ISSUE_MENTION = re.compile(_ISSUE_REF)
_CODE_SPAN = re.compile(r"`[^`]*`")
_FENCE = ("```", "~~~")

# The remainder markers — every phrase that declares work left over, in one place.
_STATUS_UNMET = ("unmet", "not met", "partly met", "partially met")
_REMAINDER_LINE = re.compile(
    r"^\W*(?:unmet|remaining after this (?:pr|pull request))\W*:\s*(?P<item>\S.*)$", re.IGNORECASE
)
_STAYS_ON = re.compile(rf"\b(?:stays?|remains?)\s+on\s+{_ISSUE_REF}", re.IGNORECASE)
_DECLARES_OPEN = re.compile(
    r"\b(?:does\s*n[o']t|will\s*n[o']t|won't)\s+close\b"
    r"|\b(?:issue|ticket)\s+(?:remains|stays)\s+open\b"
    r"|\b(?:keeps?|leaves?)\s+(?:the\s+)?(?:issue|ticket)\s+open\b",
    re.IGNORECASE,
)
_NOTHING_LEFT = frozenset({"none", "n/a", "nothing", "no", "nil"})
_UNPROVEN = "the pull request neither closes the issue nor is delivered on the default branch"

_ITEM_CAP = 300
_REWORK_FROM = Ticket.rework_source_states()
_REOPEN_FROM = frozenset({Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED})
_HOLD_KEY = "partial_merge_hold"


class PrLink(StrEnum):
    NONE = "none"
    NON_CLOSING = "non_closing"
    CLOSING = "closing"


def capped_remainder_item(item: str) -> str:
    return item[:_ITEM_CAP].strip()


def _says_nothing_left(item: str) -> bool:
    words = re.sub(r"[^\w/ ]+", " ", plain(item)).split()
    return not words or words[0] in _NOTHING_LEFT


def _link_of(body: str, ticket: Ticket, request: PrRef, *, closing: bool = True) -> PrLink:
    if closing and closes_issue_url(body, issue_url=ticket.issue_url, request=request):
        return PrLink.CLOSING
    if any(
        names_issue(match["ref"], issue_url=ticket.issue_url, request=request)
        for match in _ISSUE_MENTION.finditer(body)
    ):
        return PrLink.NON_CLOSING
    return PrLink.NONE


def _prose_lines(lines: list[str]) -> list[str]:
    prose: list[str] = []
    fenced = False
    for raw in lines:
        stripped = raw.lstrip()
        if stripped.startswith(_FENCE):
            fenced = not fenced
        elif not fenced and not stripped.startswith(">"):
            prose.append(raw)
    return prose


def _status_table_items(lines: list[str]) -> "Iterator[tuple[str, str]]":
    status_column = -1
    for line in lines:
        if not line.lstrip().startswith("|"):
            status_column = -1
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if status_column < 0:
            status_column = next((i for i, cell in enumerate(cells) if plain(cell) == "status"), -1)
        elif status_column < len(cells) and plain(cells[status_column]).startswith(_STATUS_UNMET):
            yield line, cells[0]


def _marker_line_items(lines: list[str], ticket: Ticket, request: PrRef) -> "Iterator[tuple[str, str]]":
    for raw in lines:
        line = raw.strip().lstrip("-*• ").strip()
        if not line or raw.lstrip().startswith("|"):
            continue
        prose = _CODE_SPAN.sub(lambda span: " " * len(span.group()), line)
        if (match := _REMAINDER_LINE.match(prose)) and not _says_nothing_left(match.group("item")):
            yield raw, line[match.start("item") : match.end("item")]
        elif _DECLARES_OPEN.search(prose) or any(
            names_issue(m["ref"], issue_url=ticket.issue_url, request=request) for m in _STAYS_ON.finditer(prose)
        ):
            yield raw, line


def _declared_remainder(body: str, ticket: Ticket, request: PrRef) -> list[tuple[str, str]]:
    lines = _prose_lines(body.splitlines())
    return [*_status_table_items(lines), *_marker_line_items(lines, ticket, request)]


def _issue_or_failure(query: CodeHostQuery, ticket: Ticket) -> tuple[IssueRead | None, str]:
    try:
        return read_issue(query.backend, ticket.issue_url), ""
    except IssueUnreadableError:
        return None, "issue state unreadable"
    except Exception:  # core never imports backends (§17.6.2), so a 404 or forge error cannot be named
        logger.warning("partial merge: could not read %s", ticket.issue_url, exc_info=True)
        return None, "issue unreadable on the forge"


@dataclass(frozen=True, slots=True)
class MergedPrReading:
    link: PrLink = PrLink.NONE
    unmet: tuple[str, ...] = ()
    unreadable: str = ""
    issue: IssueRead | None = field(default=None, compare=False)
    unproven: str = ""

    @property
    def leaves_remainder(self) -> bool:
        return self.link is PrLink.NON_CLOSING and bool(self.unmet)

    def settlement_refusal(self, ticket: Ticket) -> str:
        if self.unreadable or not holds_on_issue(ticket):
            return self.unreadable
        if self.link is PrLink.NONE:
            return "the pull request has no verified link to the issue"
        return self.unproven

    def record_for(self, merged_pr: str) -> PartialMergeRemainder:
        ref = pr_ref_from_url(merged_pr)
        key = f"{ref.slug}#{ref.pr_id}" if ref else merged_pr
        return PartialMergeRemainder(merged_pr=key.casefold(), unmet=list(self.unmet))

    @classmethod
    def parse(
        cls, body: str, ticket: Ticket, issue: IssueRead | None = None, *, request: PrRef, closing: bool = True
    ) -> "MergedPrReading":
        link = _link_of(body, ticket, request, closing=closing)
        if link is not PrLink.NON_CLOSING or (issue is not None and not issue.is_open):
            return cls(link, issue=issue)
        declared = _declared_remainder(body, ticket, request)
        unmet = [item for _, item in declared]
        unproven = ""
        if issue is not None:
            sources = {row for row, _ in declared}
            delivered = "\n".join(line for line in body.splitlines() if line not in sources)
            items = issue.items_for(ticket)
            unmet += unechoed(items, delivered)
            unproven = "" if unmet or items or issue.umbrella(ticket) else _UNPROVEN
        remainder = tuple(dict.fromkeys(capped_remainder_item(item) for item in unmet))
        return cls(link, remainder, issue=issue, unproven=unproven)

    @classmethod
    def read(cls, query: CodeHostQuery, ticket: Ticket, *, with_issue: bool = False) -> "MergedPrReading":
        """What the merged body and its linked issue say is left; unreadable when either does not answer."""
        if not holds_on_issue(ticket):
            return cls()
        issue, failure = _issue_or_failure(query, ticket) if with_issue else (None, "")
        if failure:
            return cls(unreadable=failure)
        try:
            message = query.pr_message()
        except Exception:
            logger.warning("partial merge: could not read the body of %s", ticket.issue_url, exc_info=True)
            message = None
        if message is None:
            return cls(unreadable="pull request body unreadable", issue=issue)
        ref = pr_ref_from_url(message.url) or query.ref
        try:
            closing = _forge_closes(query.backend, ticket, ref)
        except Exception:
            logger.warning("Could not read the closing relation for %s", ticket.issue_url, exc_info=True)
            return cls(unreadable="closing relation unreadable", issue=issue)
        if not closing and issue is None and _link_of(message.body, ticket, ref, closing=False) is not PrLink.NONE:
            issue, failure = _issue_or_failure(query, ticket)
            if failure:
                return cls(unreadable=failure)
        reading = (
            cls(PrLink.CLOSING, issue=issue)
            if closing
            else cls.parse(message.body, ticket, issue, request=ref, closing=False)
        )
        return reading.with_default_delivery(ticket, ref)

    def with_default_delivery(self, ticket: Ticket, request: PrRef) -> "MergedPrReading":
        if not self.unproven or self.issue is None:
            return self
        try:
            delivered = delivered_on_default_branch(ticket, self.issue.payload, landed=_landed_commit(ticket, request))
        except DeliveryConfigurationError as fault:
            return replace(self, unproven=f"{self.unproven}: {fault}")
        except Exception:
            logger.warning("partial merge: could not read default-branch delivery for %s", ticket.pk, exc_info=True)
            return MergedPrReading(unreadable="default-branch delivery unreadable", issue=self.issue)
        return replace(self, unproven="") if delivered else self


def _landed_commit(ticket: Ticket, request: PrRef) -> str:
    """The commit *request* landed at by *ticket*'s merge audit or recorded forge merge; ``""`` if neither names it."""
    if audit := next((row for row in landed_audits(ticket) if audit_pr_ref(row).same_pr(request)), None):
        return audit.merged_sha.strip().lower()
    recorded = ForgeMerge.recorded(ticket)
    return recorded.merged_sha.lower() if recorded is not None and recorded.ref.same_pr(request) else ""


def _query_for(ref: PrRef) -> CodeHostQuery | None:
    try:
        return CodeHostQuery.for_ref(ref)
    except Exception:
        logger.exception("partial merge: no code host resolves for %s#%s", ref.slug, ref.pr_id)
        return None


def read_merged_pr(clear: MergeClear, repo_slug: str) -> MergedPrReading:
    """What the just-merged pull request says about its ticket's issue; unreadable when the forge does not answer."""
    slug = repo_slug or clear.slug
    ticket = clear.ticket or PullRequest.objects.owning_ticket(slug=slug, pr_id=clear.pr_id)
    if ticket is None or not holds_on_issue(ticket):
        return MergedPrReading()
    ref = PrRef(slug=slug, pr_id=clear.pr_id, host_kind=resolve_host_kind(clear, repo_slug=slug))
    query = _query_for(ref)
    return MergedPrReading.read(query, ticket) if query else MergedPrReading(unreadable="code host unresolvable")


def read_merged_pr_at(ticket: Ticket, latest: LastMergedPr | None) -> tuple[MergedPrReading, str]:
    """The reading of the *latest* merged pull request a caller looked up, with its URL for the audit line."""
    if latest is None:
        return MergedPrReading(unreadable="last merged pull request unknown"), ""
    url, ref = latest
    query = _query_for(ref)
    reading = MergedPrReading.read(query, ticket) if query else MergedPrReading(unreadable="code host unresolvable")
    return reading, url


def _branches_bound_to_merged_prs(ticket: Ticket) -> list[tuple[str, str]]:
    """The ``pr_url_by_branch`` entries ship would adopt as if the merged pull request were still the branch's."""
    merged_urls = set(
        PullRequest.objects.filter(ticket=ticket, state=PullRequest.State.MERGED).values_list("url", flat=True)
    )
    bound = (ticket.extra or {}).get("pr_url_by_branch")
    bound = bound if isinstance(bound, dict) else {}
    return [("pr_url_by_branch", branch) for branch, url in bound.items() if url in merged_urls]


def _remainder_listing(reading: MergedPrReading) -> str:
    return f"Open after that merge ({len(reading.unmet)}):\n" + "\n".join(f"- {item}" for item in reading.unmet)


def planning_enabled() -> bool:
    return resolve_active_mode().state_for("dispatch")


def recorded_remainder(ticket: Ticket) -> PartialMergeRemainder | None:
    raw = (ticket.extra or {}).get(_HOLD_KEY)
    if not isinstance(raw, dict):
        return None
    merged_pr, unmet = raw.get("merged_pr"), raw.get("unmet")
    if (
        not isinstance(merged_pr, str)
        or not isinstance(unmet, list)
        or not all(isinstance(item, str) for item in unmet)
    ):
        return None
    return PartialMergeRemainder(merged_pr=merged_pr, unmet=[str(item) for item in unmet])


def _retain_remainder(ticket: Ticket, record: PartialMergeRemainder) -> None:
    ticket.refresh_from_db()
    ticket.merge_extra(set_keys={_HOLD_KEY: record}, pop_keys=_branches_bound_to_merged_prs(ticket))


def _can_hold_locked(
    ticket: Ticket, listing: str, *, settled: bool, defer: bool = False, new_workstream: bool = False
) -> bool:
    holdable = ticket.state in (
        Ticket.merged_states()
        if settled
        else _REOPEN_FROM | _REWORK_FROM | Ticket.EARLY_STATES | ({Ticket.State.PLAN_RECORDED} if defer else set())
    )
    if not holdable or ticket.role != Ticket.Role.AUTHOR:
        return False
    if settled and ticket.tasks.filter(status__in=Task.Status.active()).exists():
        return False
    if (
        not defer
        and not new_workstream
        and ticket.tasks.filter(phase="planning", execution_reason__endswith=listing).exists()
    ):
        logger.info("partial merge: ticket %s already planned this remainder; not reopening again", ticket.pk)
        return False
    return True


def preview_remainder_hold(
    ticket: Ticket, reading: MergedPrReading, *, settled: bool = True, merged_pr: str = ""
) -> str | None:
    listing = _remainder_listing(reading)
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        record = reading.record_for(merged_pr)
        if not settled and recorded_remainder(locked) == record and was_reopened_over(locked, record["merged_pr"]):
            return None
        return (
            locked.state
            if _can_hold_locked(
                locked,
                listing,
                settled=settled,
                defer=not planning_enabled(),
                new_workstream=recorded_remainder(locked) is not None,
            )
            else None
        )


def hold_for_remainder(
    ticket: Ticket, reading: MergedPrReading, *, merged_pr: str, settled: bool = False
) -> "Task | None":
    """Queue one planning task for a merged PR's remainder.

    Planning completes only from an early state, so a shipped or coded ticket goes back to
    ``work_started`` through the transition it already has. The stamp keeps the board's
    per-tick reconcile from merging the same pull request again.
    """
    listing = _remainder_listing(reading)
    record = reading.record_for(merged_pr)
    intent = (
        f"{merged_pr} merged without closing the issue. Start the remainder on a fresh branch from the default "
        f"branch; the merged one has landed.\n{listing}"
    )
    try:
        with transaction.atomic():
            locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
            previous = recorded_remainder(locked)
            defer = not planning_enabled()
            if not _can_hold_locked(locked, listing, settled=settled, defer=defer, new_workstream=previous is not None):
                if not settled and locked.role == Ticket.Role.AUTHOR:
                    _retain_remainder(locked, record)
                return None
            if previous == record and not settled and was_reopened_over(locked, record["merged_pr"]):
                return None
            if settled or locked.state in _REOPEN_FROM:
                locked.reopen()
            elif locked.state in _REWORK_FROM:
                locked.rework()
            stamp_reopened_over(locked)
            locked.save()
            _retain_remainder(locked, record)
            task = None if defer else locked.begin_planning(intent=intent)
    except (InvalidTransitionError, TransitionNotAllowed):
        if not settled and ticket.role == Ticket.Role.AUTHOR:
            _retain_remainder(ticket, record)
        logger.warning("partial merge: ticket %s could not be held; leaving its remainder unsettled", ticket.pk)
        return None
    finally:
        ticket.refresh_from_db()
    return task


def blocks_settlement(ticket: Ticket, reading: MergedPrReading, *, merged_pr: str, dry_run: bool = False) -> bool:
    """Whether the merge must not move the ticket to ``merged``; a remainder is held (planned) as a side effect."""
    if refusal := reading.settlement_refusal(ticket):
        logger.warning("partial merge: %s left ticket %s unsettled (%s)", merged_pr, ticket.pk, refusal)
        return True
    if not reading.leaves_remainder:
        if not dry_run and _HOLD_KEY in (ticket.extra or {}):
            ticket.merge_extra(pop_keys=[_HOLD_KEY])
        return False
    if dry_run:
        return True
    hold_for_remainder(ticket, reading, merged_pr=merged_pr)
    return True


def _forge_closes(host: "CodeHostBackend", ticket: Ticket, request: PrRef) -> bool:
    if not isinstance(host, RelatedRequestReader):
        msg = "Forge closing relations unavailable"
        raise TypeError(msg)
    for row in host.list_issue_related_prs(issue_url=ticket.issue_url):
        related = pr_ref_from_url(str(row.get("url") or ""))
        if (
            related
            and request.host
            and related.same_pr(request)
            and row.get("closes") is True
            and row.get("state") == "merged"
        ):
            return True
    return False


def _merged_pull_request_closes(host: "CodeHostBackend", ticket: Ticket) -> bool:
    for row in PullRequest.objects.filter(ticket=ticket, state=PullRequest.State.MERGED):
        if ref := pr_ref_from_url(row.url):
            try:
                if _forge_closes(host, ticket, ref):
                    return True
            except Exception:
                logger.warning("Could not read the closing relation for %s", row.url, exc_info=True)
    return False


def completion_refusal(host: "CodeHostBackend", issue_url: str) -> str:
    """Why *issue_url* may not be closed as completed, or ``""`` when a delivery covers it."""
    tickets = Ticket.objects.filter(issue_url=issue_url, role=Ticket.Role.AUTHOR)
    if tickets.filter(state=Ticket.State.DELIVERED).exists() or any(
        _merged_pull_request_closes(host, ticket) for ticket in tickets.filter(state__in=Ticket.merged_states())
    ):
        return ""
    return (
        f"{issue_url} has no delivered ticket and no merged pull request that closes it, so it cannot be closed as "
        "completed; close it as not_planned, or deliver the work first"
    )
