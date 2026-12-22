from dataclasses import dataclass, field
from typing import Any

import pytest
from django.test import TestCase

from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.core.models import ReviewRequestPost, ReviewVerdict, ScannedBroadcast, Session, Task, Ticket
from teatree.loop.scanners.review_done_ack import ReviewDoneAckScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from tests._broadcast_scan_kit import (
    CHANNEL,
    TS,
    GitlabForge,
    answer,
    api_url,
    enter_present_posture,
    mr_url,
    scan_message,
)
from tests._forge_heads import forge_shows

pytestmark = [pytest.mark.usefixtures("factory_scene"), pytest.mark.real_review_routes]

_COLLEAGUES, _OWNERS, _BOTS = 12, 13, 14
_HEAD = "abc123"


@dataclass
class _Slack(NoopMessagingBackend):
    reactions: list[tuple[str, str, str]] = field(default_factory=list)

    def react_routed(self, *, channel: str, ts: str, emoji: str, **_kwargs: Any) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}


class TestAReviewRequestTheBroadcastScannerRecordedGetsTheDoneReaction(TestCase):
    def setUp(self) -> None:
        forge = GitlabForge(
            {
                api_url("example-product", _COLLEAGUES): answer(author="a-colleague"),
                api_url("example-product", _OWNERS): answer(author="the-owner"),
                api_url("example-product", _BOTS): answer(author="factory-bot"),
            }
        )
        enter_present_posture(self, forge)
        self.slack = _Slack()

    def _review(self, iid: int, *, operator: str = "") -> str:
        url = mr_url("example-product", iid)
        scan_message(f"please review {url}", owner_identities=(operator,) if operator else ())
        ticket = Ticket.objects.create(issue_url=url, overlay=FACTORY_OVERLAY, role=Ticket.Role.REVIEWER)
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_DELIVERED)
        ReviewVerdict.objects.create(
            ticket=ticket,
            slug="example-group/example-product",
            pr_id=iid,
            reviewed_sha=_HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
            reviewer_identity_normalized="cold-reviewer",
            blast_class="logic",
            gh_verify_result="green",
        )
        forge_shows(url, head=_HEAD)
        ReviewDoneAckScanner(messaging=self.slack, overlay_name=FACTORY_OVERLAY).scan()
        return url

    def test_a_colleagues_request_is_only_a_scanned_broadcast_and_still_gets_it(self) -> None:
        url = self._review(_COLLEAGUES)

        assert ScannedBroadcast.objects.filter(channel=CHANNEL, slack_ts=TS).count() == 1
        assert not ReviewRequestPost.objects.filter(mr_url=url).exists()
        assert self.slack.reactions == [(CHANNEL, TS, "eyes")]

    def test_the_owners_own_request_thread_gets_it(self) -> None:
        url = self._review(_OWNERS, operator="the-owner")

        assert ReviewRequestPost.objects.filter(mr_url=url).exists()
        assert self.slack.reactions == [(CHANNEL, TS, "eyes")]

    def test_the_bots_own_request_thread_gets_it(self) -> None:
        url = self._review(_BOTS, operator="factory-bot")

        assert ReviewRequestPost.objects.filter(mr_url=url).exists()
        assert self.slack.reactions == [(CHANNEL, TS, "eyes")]
