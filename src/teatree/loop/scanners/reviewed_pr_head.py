"""The one decision on a moved head of a merge request the factory took a review on: review it again.

The record is :func:`~teatree.core.modelkit.review_state.reviewed_head`, the head the review was last taken on at. Only
the mint, its re-aim and the recorder's rebind write it, and no ending of a review erases it, so a discharged, held or
failed review is watched alike; a failed run at that same head is the requeue's. The forge listing, the poll and the
merge request event all ask :meth:`ReviewedPrHeadJudge.judge`. Our own merge request has its own review lane and is
never judged here: one its author shows to be ours is classed so, marker or not.

Loop-safety: the head commit is the only trigger, so the factory's own notes, approvals and reactions never
re-trigger it; an unreadable head or merge request raises instead of reading as moved; a head held by the admission or
left alone is offered again only when it moves, the posture lifts, the draft is marked ready or a merge request event
arrives; a merge request proven merged or closed is recorded settled; the poll and the event skip a ticket whose review
is in flight, while the listing still re-aims one that waits for its run.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from teatree.config.phase_names import phase_spellings
from teatree.core.backend_protocols import CodeHostBackend, DraftState, PrOpenState
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.review_origin import classed_as_own_request
from teatree.core.modelkit.review_state import has_reviewed_head, head_moved_past_review, reviewed_head
from teatree.core.models import Task, Ticket
from teatree.core.models.ticket_review_admission import class_as_our_merge_request, hold_at, record_review_skip
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.review.pr_open_state import left_alone
from teatree.core.review.pristine import Refusal
from teatree.core.review.review_candidate import prove_own_pr
from teatree.core.review.review_exclusion import UNREAD_SOURCE_BRANCH
from teatree.core.review.unasked_review import asked_in_person, no_longer_reviewing
from teatree.loop.scanners.base import ScanSignal, SignalPayload
from teatree.loop.scanners.pr_payload import head_sha
from teatree.loop.scanners.repository_scope import review_url_admitted
from teatree.types import RawAPIDict
from teatree.utils.url_slug import PrRef, pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

_UNREAD = frozenset({Refusal.UNREADABLE, UNREAD_SOURCE_BRANCH})


class HeadUnreadableError(Exception):
    """The forge could not name the head or describe the merge request, so nothing is re-opened or ruled out."""


@dataclass(slots=True)
class ReviewedPrHeadJudge:
    """Judge whether the head of a reviewed merge request moved past the one its review was taken on at.

    ``overlay_name`` scopes the tickets so one overlay never re-reviews a sibling's merge requests.
    ``allowed_url_prefixes`` / ``competing_url_prefixes`` apply the per-overlay URL claim of the reviewer scanners.
    """

    host: CodeHostBackend
    overlay_name: str = ""
    allowed_url_prefixes: tuple[str, ...] = field(default_factory=tuple)
    competing_url_prefixes: tuple[str, ...] = field(default_factory=tuple)
    colleague_action: ClassVar[str] = COLLEAGUE_PR_REVIEW

    def judge(
        self,
        ticket: Ticket,
        *,
        listed: RawAPIDict | None = None,
        recheck_held: bool = False,
        known_open: bool = False,
    ) -> ScanSignal | None:
        """``reviewer_pr.new_sha`` when the head moved past the reviewed one, else nothing.

        *listed* is the merge request a forge listing returned. Its head is used when readable. A held head
        is judged again in full only with *recheck_held*, which a merge request event sets. *known_open* is a caller
        that read the merge request open this pass, so its state is not read again.
        """
        url = ticket.issue_url
        ref = pr_ref_from_url(url)
        if ref is None:
            return None
        head = self._head(ref, url, listed)
        if not self.moved(ticket, head) or (not recheck_held and self._held(ticket, ref, head)):
            return None
        if (not known_open and self.settled(url)) or self._ours(ticket, url):
            return None
        asked = asked_in_person(ticket)
        if not asked and no_longer_reviewing(ticket, self.host):
            return None
        raw = listed if listed is not None else self._described(ref, url)
        if not asked and (reason := left_alone(url, raw, self._overlay(ticket), host=self.host)):
            if reason in _UNREAD:
                raise HeadUnreadableError(reason)
            record_review_skip(ticket, reason, head_sha=head)
            return None
        payload: SignalPayload = {
            "url": url,
            "head_sha": head,
            "previous_sha": reviewed_head(ticket.extra),
            "overlay": self.overlay_name,
            "trigger": "reviewed_head_moved",
            "raw": raw,
        }
        return ScanSignal(kind="reviewer_pr.new_sha", summary=f"Review needed: {url}", payload=payload)

    @staticmethod
    def moved(ticket: Ticket, head: str) -> bool:
        return head_moved_past_review(ticket.extra, head)

    def reviewed(self, url: str) -> list[Ticket]:
        """This overlay's reviewer tickets of the merge request at *url* that record a reviewed head."""
        candidates = Ticket.objects.filter(has_reviewed_head(), role="reviewer", issue_url__iexact=url)
        if self.overlay_name:
            candidates = candidates.filter(overlay=self.overlay_name)
        return [ticket for ticket in candidates.order_by("pk") if reviewed_head(ticket.extra)]

    def owned(self, url: str) -> list[Ticket]:
        """The reviewed tickets of a colleague's merge request whose review the factory may still advance."""
        return [
            ticket
            for ticket in self.reviewed(url)
            if not classed_as_own_request(ticket.extra)
            and ticket.admits_review()
            and self._url_allowed(ticket.issue_url)
        ]

    def watched(self, url: str) -> list[Ticket]:
        """:meth:`owned`, less a ticket whose review is in flight: the poll and the event leave that run alone."""
        from teatree.core.models.ticket_external_review import REVIEW_PHASE

        busy = set(
            Task.objects.filter(
                phase__in=phase_spellings(REVIEW_PHASE),
                status__in=Task.Status.active(),
                ticket__issue_url__iexact=url,
            ).values_list("ticket_id", flat=True)
        )
        return [ticket for ticket in self.owned(url) if ticket.pk not in busy]

    def settled(self, url: str) -> bool:
        """Record a merged or closed request. Only a confirmed open request returns False."""
        from teatree.core.models.ticket_external_review import record_settled_reviews

        try:
            state = self.host.get_pr_open_state(pr_url=url)
        except Exception as exc:
            msg = f"could not read the open state of {url}"
            raise HeadUnreadableError(msg) from exc
        if state == PrOpenState.OPEN:
            return False
        if state not in {PrOpenState.MERGED, PrOpenState.CLOSED}:
            msg = f"the forge did not say whether {url} is open"
            raise HeadUnreadableError(msg)
        record_settled_reviews(url, state.value)
        return True

    def _ours(self, ticket: Ticket, url: str) -> bool:
        proof = prove_own_pr(url, self.host)
        if proof.provably_ours:
            class_as_our_merge_request(ticket)
            return True
        if proof.provably_a_colleagues:
            return False
        msg = f"the forge did not prove that a colleague opened {url}"
        raise HeadUnreadableError(msg)

    def _held(self, ticket: Ticket, ref: PrRef, head: str) -> bool:
        reason = hold_at(ticket, head)
        if reason != Refusal.DRAFT:
            return bool(reason)
        return self.host.fetch_pr_draft_state(slug=ref.slug, pr_id=ref.pr_id) != DraftState.NOT_DRAFT

    @staticmethod
    def _overlay(ticket: Ticket) -> "OverlayBase | None":
        return get_all_overlays().get(ticket.overlay)

    def _head(self, ref: PrRef, url: str, listed: RawAPIDict | None) -> str:
        listed_sha = head_sha(listed).strip() if listed is not None else ""
        if head := LiveHeadRead.of(listed_sha, require_commit=True).sha:
            return head
        live_sha = self.host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id).strip()
        head = LiveHeadRead.of(live_sha, require_commit=True).sha
        if not head:
            msg = f"the forge named no head for {url}"
            raise HeadUnreadableError(msg)
        return head

    def _described(self, ref: PrRef, url: str) -> RawAPIDict:
        """Who opened the merge request and from which branch, so the mint leaves a Renovate one to its own lane."""
        facts = self.host.fetch_pr_ownership_facts(slug=ref.slug, pr_id=ref.pr_id)
        if not facts:
            msg = f"the forge did not describe {url}"
            raise HeadUnreadableError(msg)
        return {**facts, "web_url": url}

    def _url_allowed(self, url: str) -> bool:
        return review_url_admitted(url, self.allowed_url_prefixes, self.competing_url_prefixes)
