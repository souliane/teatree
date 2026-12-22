"""The poll of the head watch: every review the factory took on, while its merge request is not known merged or closed.

A forge reviewer request is also listed by :class:`~teatree.loop.scanners.reviewer_prs.ReviewerPrsScanner`. A review
asked in a review channel, handed over there or ordered by the person's own message is on no forge list, and a missed
merge request event must not end a review, so this poll runs the head watch (:class:`ReviewedPrHeadJudge`) for every
reviewer ticket that records a reviewed head, whatever its origin. A personal instance stops at the pickup window: a
review whose last run is older is read no more, and comes back by a listing, an event or an ask. The state is read once
a poll, first, so one merged or closed is recorded settled and read no more. A merge request that cannot be read is
logged and read again on the next poll; the others are still judged.
"""

import logging
from dataclasses import dataclass
from typing import ClassVar

from teatree.config.phase_names import REVIEW_PHASES
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.modelkit.review_state import has_reviewed_head
from teatree.core.models import Ticket
from teatree.core.review.unasked_review import ReviewersUnreadableError
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.reviewed_pr_head import HeadUnreadableError, ReviewedPrHeadJudge
from teatree.pickup_window import pickup_window_start

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AskedReviewHeadScanner:
    judge: ReviewedPrHeadJudge
    colleague_action: ClassVar[str] = COLLEAGUE_PR_REVIEW
    name: str = "asked_review_heads"

    def scan(self) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        for url in self._reviewed_urls():
            try:
                watched = self.judge.watched(url)
                if not watched or self.judge.settled(url):
                    continue
                judged = [self.judge.judge(ticket, known_open=True) for ticket in watched]
            except (HeadUnreadableError, ReviewersUnreadableError) as unread:
                logger.warning("head watch of %s: %s; read again on the next poll", url, unread)
                continue
            except Exception:
                logger.exception("head watch of %s failed; read again on the next poll", url)
                continue
            signals.extend(signal for signal in judged if signal is not None)
        return signals

    def _reviewed_urls(self) -> list[str]:
        from teatree.core.models.ticket_external_review import settled_reviews

        reviewed = (
            Ticket.objects.filter(has_reviewed_head(), role=Ticket.Role.REVIEWER)
            .exclude(state=Ticket.State.IGNORED)
            .exclude(settled_reviews())
        )
        if (window := pickup_window_start()) is not None:
            reviewed = reviewed.filter(tasks__phase__in=REVIEW_PHASES, tasks__created_at__gte=window)
        if self.judge.overlay_name:
            reviewed = reviewed.filter(overlay=self.judge.overlay_name)
        return sorted(set(reviewed.values_list("issue_url", flat=True)))
