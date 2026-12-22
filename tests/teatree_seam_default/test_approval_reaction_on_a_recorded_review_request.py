from unittest.mock import create_autospec

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ReviewVerdict, ScannedBroadcast, Session, Task, Ticket
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._broadcast_scan_kit import (
    CHANNEL,
    HEAD_SHA,
    TS,
    GitlabForge,
    answer,
    api_url,
    approvals,
    approvals_url,
    enter_present_posture,
    mr_url,
    refusal,
    scan_message,
)
from tests._forge_heads import forge_shows
from tests._owner_aliases import register_owner_aliases

pytestmark = [pytest.mark.usefixtures("factory_scene"), pytest.mark.real_review_routes]

_GREEN_CHECK = (CHANNEL, TS, "white_check_mark")


def _reviewed_here(iid: int, ticket: Ticket | None = None) -> None:
    ReviewVerdict.objects.create(
        ticket=ticket,
        slug="example-group/example-product",
        pr_id=iid,
        reviewed_sha=HEAD_SHA,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity="cold-reviewer",
        reviewer_identity_normalized="cold-reviewer",
        blast_class="logic",
        gh_verify_result="green",
    )


class TestAnApprovedOpenMrKnownOnlyAsABroadcastGetsTheGreenCheck(TestCase):
    def setUp(self) -> None:
        register_owner_aliases("the-owner")
        self.forge = GitlabForge({})
        enter_present_posture(self, self.forge)
        self.slack = create_autospec(MessagingBackend, instance=True)
        self.slack.user_id = "U0OWNER"
        self.slack.react_routed.return_value = {"ok": True}

    def _forge_says(self, iid: int, *, upvotes: int = 0, approved_by: str = "") -> None:
        self.forge.answers[api_url("example-product", iid)] = answer(upvotes=upvotes)
        self.forge.answers[approvals_url("example-product", iid)] = approvals(approved_by=approved_by)
        forge_shows(mr_url("example-product", iid), approved=bool(approved_by), head=HEAD_SHA)

    def _scan(self, *iids: int) -> list[tuple[str, str, str]]:
        text = " ".join(f"please review {mr_url('example-product', iid)}" for iid in iids)
        scan_message(text, backend=self.slack, author="U0COLLEAGUE")
        return [
            (call.kwargs["channel"], call.kwargs["ts"], call.kwargs["emoji"])
            for call in self.slack.react_routed.call_args_list
        ]

    def _a_review_already_covers_the_broadcast(self, iid: int) -> None:
        ticket = Ticket.objects.create(issue_url=mr_url("example-product", iid), overlay=FACTORY_OVERLAY)
        session = Session.objects.create(ticket=ticket, agent_id="external-review")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
        assert ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS).attach_reviewer_task(str(task.pk))
        _reviewed_here(iid, ticket)

    def test_the_check_lands_once_the_forge_approves_a_broadcast_a_review_already_covers(self) -> None:
        self._forge_says(21, upvotes=1)
        assert self._scan(21) == []
        self._a_review_already_covers_the_broadcast(21)

        self._forge_says(21, upvotes=1, approved_by="the-owner")

        assert self._scan(21) == [_GREEN_CHECK]
        assert self._scan(21) == [_GREEN_CHECK]

    def test_a_message_with_a_link_the_bot_cannot_read_gets_no_check(self) -> None:
        self._forge_says(24, approved_by="the-owner")
        self.forge.answers[api_url("example-product", 25)] = refusal(404)

        assert self._scan(24, 25) == []

    def test_a_message_with_one_approved_and_one_unapproved_mr_gets_no_check_yet(self) -> None:
        _reviewed_here(22)
        self._forge_says(22, approved_by="the-owner")
        self._forge_says(23)
        assert self._scan(22, 23) == []

        self._forge_says(23, approved_by="the-owner")

        assert self._scan(22, 23) == [_GREEN_CHECK]
