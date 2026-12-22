"""A shipped ticket's review request is not lost with the shipping run that opened its MR."""

import json
from contextlib import suppress
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase
from django_tasks_db.models import DBTaskResult

from teatree.core.gates.review_request_state_gate import check_reviewed_state
from teatree.core.management.commands.review_request_post import Command
from teatree.core.models import PullRequest, ReviewEvidence, Ticket
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.review.own_review_hold import OWN_REVIEW_HOLDS
from tests._send_gate import allow_forge_repos
from tests.factories import clean_review_at, our_merge_request_at
from tests.teatree_core._self_review_helpers import HELD_SHA, author_ticket, completed_self_review

pytestmark = pytest.mark.usefixtures("e2e_scene")

SLUG = "example-group/example-product"
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/112"
FORGE_SEAM = "teatree.core.review.self_review_note._code_host"
PUBLISH_TASK = "teatree.core.review.self_review_note.publish_self_review_notes"


class _Forge:
    def __init__(self, live_head: str) -> None:
        self.live_head = live_head
        self.notes: list[str] = []

    def fetch_live_head_sha(self, **_where: object) -> str:
        return self.live_head

    def list_pr_comments(self, **_where: object) -> list[dict[str, object]]:
        return [{"body": body} for body in self.notes]

    def post_pr_comment(self, *, body: str, **_where: object) -> dict[str, object]:
        self.notes.append(body)
        return {"id": len(self.notes)}


def _publish_rows() -> list[DBTaskResult]:
    return list(DBTaskResult.objects.filter(task_path=PUBLISH_TASK).order_by("enqueued_at"))


class _ShippedTicket(TestCase):
    state = Ticket.State.REVIEW_REQUESTED

    def setUp(self) -> None:
        allow_forge_repos(SLUG)
        self.ticket = author_ticket(state=self.state)
        PullRequest.objects.create(ticket=self.ticket, url=PR_URL, repo=SLUG, iid="112", overlay=self.ticket.overlay)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=HELD_SHA)
        clean_review_at(PR_URL, HELD_SHA)
        self.forge = _Forge(HELD_SHA)

    def queued_publishes(self) -> list[list[object]]:
        return [row.args_kwargs["args"] for row in _publish_rows()]

    def run_the_worker(self) -> None:
        for row in _publish_rows():
            with patch(FORGE_SEAM, return_value=self.forge):
                row.task.call(*row.args_kwargs["args"])
            row.delete()

    def request_review(self) -> dict[str, str]:
        output = StringIO()
        registered = get_all_overlays()
        with (
            our_merge_request_at(HELD_SHA, PR_URL),
            patch(
                "teatree.core.overlay_loader._discover_overlays",
                return_value={**registered, self.ticket.overlay: registered["t3-teatree"]},
            ),
            patch("teatree.core.management.commands.review_request_post.resolve_guard_target", return_value=None),
            patch.object(Command, "_draft_dm_fallback", return_value=False),
            self.captureOnCommitCallbacks(execute=True),
            suppress(SystemExit),
        ):
            call_command(
                "review_request_post",
                "--mr-url",
                PR_URL,
                "--approver",
                "the-owner",
                "--head-sha",
                HELD_SHA,
                stdout=output,
            )
        return json.loads(output.getvalue().strip().splitlines()[-1])


class TestTheShippingRunDyingAfterTheTransitionLosesNothing(_ShippedTicket):
    state = Ticket.State.PR_OPENED

    def test_the_committed_mr_open_leaves_the_note_and_its_evidence_to_the_worker(self) -> None:
        with (
            patch(FORGE_SEAM, return_value=self.forge),
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            shipped = Ticket.objects.select_for_update().get(pk=self.ticket.pk)
            shipped.release_opened_mr()
            shipped.save()

        assert self.forge.notes == []
        assert self.queued_publishes() == [[self.ticket.pk]]

        self.run_the_worker()

        assert len(self.forge.notes) == 1
        assert check_reviewed_state(self.ticket) == ""
        assert self.request_review()["reason"] == "no_review_channel_or_token"


class TestAReviewRequestedTicketWithoutItsEvidenceIsHealed(_ShippedTicket):
    def test_the_refused_review_request_queues_the_owed_note_and_the_next_request_passes(self) -> None:
        first = self.request_review()

        assert (first["action"], first["reason"]) == ("refused", "ticket_not_reviewed")
        assert self.queued_publishes() == [[self.ticket.pk]]

        self.run_the_worker()

        assert ReviewEvidence.objects.for_ticket(self.ticket).filter(head_sha=HELD_SHA).exists()
        assert self.request_review()["reason"] == "no_review_channel_or_token"
        assert len(self.forge.notes) == 1

    def test_a_head_whose_newest_review_holds_queues_nothing(self) -> None:
        completed_self_review(self.ticket, "hold", reviewed_sha=HELD_SHA)

        refused = self.request_review()

        assert refused["reason"] == OWN_REVIEW_HOLDS
        assert self.queued_publishes() == []
