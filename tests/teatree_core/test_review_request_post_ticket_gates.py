import datetime as dt
import json
from contextlib import suppress
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.management.commands.review_request_post import Command
from teatree.core.modelkit.review_origin import ORIGIN_KEY
from teatree.core.models import PullRequest, ReviewEvidence, ReviewVerdict, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.review.own_review_hold import OWN_REVIEW_HOLDS, TICKET_NOT_REVIEWED
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.review_ask_gate import own_review_hold_block
from tests.factories import ReviewVerdictFactory, clean_review_at, our_merge_request_at
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review

pytestmark = pytest.mark.usefixtures("factory_scene")

_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/47"
_PRODUCT_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/116"
_ASKED_HEAD = "b" * 40
_NIT = {"severity": "minor", "kind": "nit", "summary": "name the helper after its result", "file": "a.py", "line": 3}


def _post(*options: str, mr_url: str = _MR, reviewed: bool = True, authored: bool = True) -> dict[str, str]:
    """Ask for the review of *mr_url* at the head *options* name; *reviewed* records our clean review there first.

    Past every gate the post finds no channel, so a request no gate held reads ``no_review_channel_or_token``.
    """
    head = options[options.index("--head-sha") + 1]
    if reviewed:
        clean_review_at(mr_url, head)
    output = StringIO()
    with (
        our_merge_request_at(head, mr_url),
        patch("teatree.core.management.commands.review_request_post._owner_authorship", return_value=authored),
        patch("teatree.core.management.commands.review_request_post.resolve_guard_target", return_value=None),
        patch.object(Command, "_draft_dm_fallback", return_value=False),
        suppress(SystemExit),
    ):
        call_command("review_request_post", "--mr-url", mr_url, "--approver", "the-owner", *options, stdout=output)
    return json.loads(output.getvalue().strip().splitlines()[-1])


class TestTheTicketGatesBindOnlyATicketThatOwnsTheMergeRequest(TestCase):
    def test_a_ticketless_merge_request_outside_the_e2e_repos_passes_the_ticket_gates(self) -> None:
        outcome = _post("--head-sha", _ASKED_HEAD, mr_url=_PRODUCT_MR)

        assert outcome["reason"] == "no_review_channel_or_token"

    def test_an_owners_ticketless_frontend_merge_request_is_not_held_for_its_e2e(self) -> None:
        outcome = _post("--head-sha", _ASKED_HEAD)

        assert outcome["reason"] == "no_review_channel_or_token"

    def test_a_colleagues_ticketless_frontend_merge_request_is_not_held_for_our_e2e(self) -> None:
        outcome = _post("--head-sha", _ASKED_HEAD, authored=False)

        assert outcome["reason"] == "foreign_author"

    def test_a_colleagues_unreviewed_merge_request_arms_nothing_and_its_reviewer_ticket_stays_theirs(self) -> None:
        reviewer = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.REVIEWER, issue_url=_MR)
        PullRequest.objects.create(
            ticket=reviewer, url=_MR, repo="example-group/example-client", iid="47", overlay="t3-teatree"
        )
        arm_for_real = AutoReviewTaskDispatcher.enqueue
        with patch.object(AutoReviewTaskDispatcher, "enqueue", autospec=True, side_effect=arm_for_real) as arming:
            outcome = _post("--head-sha", _ASKED_HEAD, authored=False, reviewed=False)

        reviewer.refresh_from_db()
        assert (outcome["reason"], arming.call_args_list) == ("foreign_author", [])
        assert (reviewer.extra.get(ORIGIN_KEY), AutoReviewDispatch.objects.count()) == (None, 0)
        assert not reviewer.tasks.filter(phase="reviewing").exists()

    def test_a_colleagues_unreviewed_merge_request_no_ticket_owns_arms_nothing(self) -> None:
        arm_for_real = AutoReviewTaskDispatcher.enqueue
        with patch.object(AutoReviewTaskDispatcher, "enqueue", autospec=True, side_effect=arm_for_real) as arming:
            outcome = _post("--head-sha", _ASKED_HEAD, authored=False, reviewed=False)

        assert (outcome["reason"], arming.call_args_list) == ("foreign_author", [])
        assert (AutoReviewDispatch.objects.count(), Ticket.objects.count()) == (0, 0)

    def test_a_ticket_owned_merge_request_without_an_attestation_is_not_held_and_its_attestation_is_queued(
        self,
    ) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.PR_OPENED)
        PullRequest.objects.create(
            ticket=ticket, url=_MR, repo="example-group/example-client", iid="47", overlay="t3-teatree"
        )
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_HEAD,
        )

        outcome = _post("--head-sha", _ASKED_HEAD)

        assert outcome["reason"] == "no_review_channel_or_token"
        assert ticket.tasks.filter(phase="reviewing", execution_reason__contains=_ASKED_HEAD).count() == 1

    def test_a_ticket_owned_merge_request_without_a_review_is_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.PR_OPENED)
        PullRequest.objects.create(
            ticket=ticket, url=_MR, repo="example-group/example-client", iid="47", overlay="t3-teatree"
        )

        outcome = _post("--head-sha", _ASKED_HEAD)

        assert (outcome["action"], outcome["reason"]) == ("refused", TICKET_NOT_REVIEWED)

    def test_a_named_ticket_that_does_not_exist_is_still_refused(self) -> None:
        outcome = _post("--head-sha", _ASKED_HEAD, "--ticket-id", "999999")

        assert (outcome["action"], outcome["reason"]) == ("refused", TICKET_NOT_REVIEWED)


_HEAD = "d" * 40


class TestNoReviewRequestOverTheFactorysOwnHold(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree")
        PullRequest.objects.create(
            ticket=self.ticket, url=_MR, repo="example-group/example-client", iid="47", overlay="t3-teatree"
        )

    def test_a_hold_at_the_head_refuses_the_request(self) -> None:
        ReviewVerdictFactory(
            hold=True, ticket=self.ticket, slug="example-group/example-client", pr_id=47, reviewed_sha=_HEAD
        )

        outcome = _post("--head-sha", _HEAD)

        assert (outcome["action"], outcome["reason"]) == ("refused", OWN_REVIEW_HOLDS)

    def test_a_cold_review_with_findings_left_at_the_head_refuses_the_request(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "merge_safe", findings=[_NIT], reviewed_sha=_HEAD)

        assert "left findings to fix" in own_review_hold_block(str(ticket.pk), _HEAD, mr_url=_MR)

    def test_a_passing_review_at_the_head_lets_the_next_gate_decide(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "merge_safe", reviewed_sha=_HEAD)

        assert own_review_hold_block(str(ticket.pk), _HEAD, mr_url=_MR) == ""


class TestTheGateOnlyReadsTheReviewAtTheHead(TestCase):
    def test_a_stored_self_review_is_not_adopted_here_one_review_is_armed_and_the_request_waits(self) -> None:
        ticket = author_ticket(state=Ticket.State.PR_OPENED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=_HEAD)
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_HEAD,
        )
        PullRequest.objects.create(
            ticket=ticket,
            url=_MR,
            repo="example-group/example-client",
            iid="47",
            overlay="t3-teatree",
            create_verified_at=timezone.now() + dt.timedelta(minutes=1),
        )

        outcome = _post("--head-sha", _HEAD, reviewed=False)

        assert (outcome["action"], outcome["reason"]) == ("refused", "awaiting_cold_review")
        assert not ReviewVerdict.objects.verdicts_at(slug="example-group/example-client", pr_id=47, head_sha=_HEAD)
        armed = AutoReviewDispatch.objects.filter(slug="example-group/example-client", pr_id=47, head_sha=_HEAD)
        assert armed.count() == 1
