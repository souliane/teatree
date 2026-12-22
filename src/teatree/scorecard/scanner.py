"""Compute each card once, when its merge request or ticket has merged; store it; tell the owner in one line."""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, ClassVar

import httpx
from django.utils import timezone

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.ticket_card_title import neutral_link_label, safe_ticket_card_title
from teatree.core.models import PullRequest, ReviewRequestPost, Ticket
from teatree.core.models.usage_window_state import PARK_ATTEMPT_RETENTION_DAYS
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind
from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError
from teatree.loop.scanners.base import ScanSignal
from teatree.scorecard.badges import mr_badges
from teatree.scorecard.classes import CauseClass
from teatree.scorecard.constants import MR_KEY, SCORECARD_SIGNAL, TICKET_KEY
from teatree.scorecard.mr_card import MrFacts, MrSummary, build_mr_card, read_facts
from teatree.scorecard.ticket_card import build_ticket_card
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

#: Forge reads cost about four GETs each; a tick takes a few merge requests, the next tick the rest.
MAX_MR_CARDS_PER_TICK = 3
#: A card stored before badges existed gets them from its own fields: no forge read, so a tick can take many.
MAX_BADGE_BACKFILLS_PER_TICK = 20
#: Only a merge this recent gets a card: older merges would send the owner one line each, all at once.
RECENT_MERGE = timedelta(hours=24)

type FactsReader = Callable[..., MrFacts]


def _key(kind: str, url: str) -> str:
    ref = pr_ref_from_url(url)
    return f"{SCORECARD_SIGNAL}:{kind}:{ref.short if ref else url}"


def _named(url: str, ticket: Ticket, merge_request_titles: list[str]) -> str:
    """What a scorecard line is about: the ticket's title, as a link to *url* when there is one."""
    title = safe_ticket_card_title(
        ticket.card_description,
        ticket.extra,
        neutral_link_label(url),
        url=url,
        merge_request_titles=merge_request_titles,
    )
    return f"<{url}|{title}>" if url.startswith(("https://", "http://")) else title


def _factory_share(hours: Mapping[str, float]) -> str:
    return f"{hours[CauseClass.FACTORY]:.1f} of them on the factory's side."


@dataclass(slots=True)
class ScorecardScanner:
    """Read merge evidence and send the two scorecards to the admins under any active follow-up preset."""

    colleague_action: ClassVar[str | None] = None
    overlay_name: str
    ours: tuple[str, ...] = ()
    clock: Callable[[], datetime] = timezone.now
    read: FactsReader = read_facts
    name: str = field(default="factory_scorecard", init=False)

    def scan(self) -> list[ScanSignal]:
        signals = self._merge_request_cards()
        signals.extend(self._ticket_cards())
        self._badge_old_cards()
        return signals

    def _badge_old_cards(self) -> None:
        stored = Ticket.objects.filter(overlay=self.overlay_name, extra__has_key=MR_KEY).iterator()
        waiting = (
            (ticket, url, card)
            for ticket in stored
            for url, card in ticket.extra[MR_KEY].items()
            if isinstance(card, dict) and "badges" not in card
        )
        for ticket, url, card in islice(waiting, MAX_BADGE_BACKFILLS_PER_TICK):
            try:
                badges = mr_badges(card)
            except KeyError:  # a line stored by another writer carries none of the fields the badges come from
                continue
            ticket.merge_extra(merge_into_dicts={MR_KEY: {url: {**card, "badges": badges}}})

    def _merge_request_cards(self) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        recent = self.clock() - RECENT_MERGE
        merged = (
            PullRequest.objects.filter(
                state=PullRequest.State.MERGED,
                ticket__overlay=self.overlay_name,
                ticket__transitions__to_state=Ticket.State.MERGED,
                ticket__transitions__created_at__gte=recent,
            )
            .select_related("ticket")
            .distinct()
            .order_by("-pk")
        )
        pending = (pr for pr in merged.iterator() if pr.url not in ((pr.ticket.extra or {}).get(MR_KEY) or {}))
        for pr in islice(pending, MAX_MR_CARDS_PER_TICK):
            signal = self._one_merge_request(pr)
            if signal is not None:
                signals.append(signal)
        return signals

    def _one_merge_request(self, pr: PullRequest) -> ScanSignal | None:
        requested = (
            pr.review_requested_at
            or ReviewRequestPost.objects.filter(mr_url=pr.url).values_list("created_at", flat=True).first()
        )
        try:
            facts = self.read(pr.url, ours=self.ours, review_requested_at=requested)
        except (httpx.HTTPError, MergeRequestUnreadableError, KeyError, ValueError) as unreadable:
            return ScanSignal(kind="scorecard_unreadable", summary=f"{pr.url}: {unreadable}", payload={"url": pr.url})
        card = build_mr_card(ticket=pr.ticket, facts=facts)
        pr.ticket.merge_extra(merge_into_dicts={MR_KEY: {pr.url: card.to_dict()}})
        named = _named(pr.url, pr.ticket, [facts.title])
        notify_user(
            f"{named} merged {card.push_to_merge_hours:.1f} hours after its first push, "
            f"{_factory_share(card.hours)} Nothing needed.",
            kind=NotifyKind.INFO,
            idempotency_key=_key("mr", pr.url),
            audience=NotifyAudience.ADMIN_DELIVERY,
        )
        return None

    def _ticket_cards(self) -> list[ScanSignal]:
        recent = self.clock() - RECENT_MERGE
        waiting = (
            Ticket.objects.filter(
                overlay=self.overlay_name,
                pull_requests__state=PullRequest.State.MERGED,
                transitions__to_state=Ticket.State.MERGED,
                transitions__created_at__gte=recent,
            )
            .exclude(extra__has_key=TICKET_KEY)
            .distinct()
        )
        for ticket in waiting:
            self._one_ticket(ticket)
        return []

    def _one_ticket(self, ticket: Ticket) -> None:
        states = list(PullRequest.objects.filter(ticket=ticket).values_list("url", "state"))
        if any(state not in {PullRequest.State.MERGED, PullRequest.State.CLOSED} for _url, state in states):
            return
        stored: dict[str, Any] = (ticket.extra or {}).get(MR_KEY) or {}
        merged = [url for url, state in states if state == PullRequest.State.MERGED]
        if not merged or any(url not in stored for url in merged):
            return
        cards = [stored[url] for url in merged]
        merged_at = max(datetime.fromisoformat(str(card["merged_at"])) for card in cards)
        card = build_ticket_card(ticket, merged_at=merged_at, mr_cards=[MrSummary.from_dict(each) for each in cards])
        retained = card.window_start >= self.clock() - timedelta(days=PARK_ATTEMPT_RETENTION_DAYS)
        ticket.merge_extra(set_keys={TICKET_KEY: {**card.to_dict(), "parks_retained": retained}})
        titles = [str(each.get("title") or "") for each in cards]
        notify_user(
            f"{_named(ticket.issue_url, ticket, titles)} is done, {card.elapsed_hours:.1f} hours from start to merge, "
            f"{_factory_share(card.hours)} Nothing needed.",
            kind=NotifyKind.INFO,
            idempotency_key=f"{SCORECARD_SIGNAL}:ticket:{ticket.pk}",
            audience=NotifyAudience.ADMIN_DELIVERY,
        )
