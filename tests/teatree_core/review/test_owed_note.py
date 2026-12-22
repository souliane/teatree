"""The note a merge waits for: it is posted for every review that lets the merge through, so no wait lasts for good."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.models import PullRequest, ReviewEvidence, ReviewVerdict, Ticket
from teatree.core.models.finding_standard import Finding
from teatree.core.review.owed_note import publish_owed_note, queue_owed_note
from teatree.core.review.self_review_note import MARKER_PREFIX, SelfReviewNote
from tests._send_gate import allow_forge_repos
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review, head
from tests.teatree_core.conftest import seed_merge_safe_verdict
from tests.teatree_core.review.test_self_review_note import BLOCKER, FORGE_SEAM, NIT, _Forge

SLUG = "acme/backend"
PR_URL = f"https://github.com/{SLUG}/pull/7"
US = "factory-bot"


class _NamedForge(_Forge):
    """A forge that names the login our token signs in as, and the author of each note."""

    @staticmethod
    def current_user() -> str:
        return US


class _OwedNote(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(SLUG)
        self.forge = _NamedForge(head(1))
        self.enterContext(patch(FORGE_SEAM, return_value=self.forge))

    def owned_by(self, ticket: Ticket) -> Ticket:
        PullRequest.objects.record_opened(ticket=ticket, url=PR_URL, overlay=ticket.overlay)
        return ticket

    def passes_the_merge(self) -> bool:
        ours = [{"user": {"login": US}, **note} for note in self.forge.notes]
        return SelfReviewNote.merge_refusal(ours, head(1), writers=(US,)) == ""


class TestTheOwedNoteIsPosted(_OwedNote):
    def test_a_pull_request_no_ticket_owns_gets_the_note_alone(self) -> None:
        seed_merge_safe_verdict(slug=SLUG, pr_id=7, sha=head(1))

        publish_owed_note.call(PR_URL)
        publish_owed_note.call(PR_URL)

        assert len(self.forge.notes) == 1
        assert self.passes_the_merge()
        assert not ReviewEvidence.objects.exists()

    def test_a_pull_request_no_ticket_owns_and_no_review_judged_gets_nothing(self) -> None:
        said = publish_owed_note.call(PR_URL)

        assert "nothing posted" in said
        assert self.forge.notes == []

    def test_a_passing_verdict_that_named_a_nit_still_leaves_its_note(self) -> None:
        ReviewVerdict.record(
            pr_id=7,
            slug=SLUG,
            reviewed_sha=head(1),
            verdict="merge_safe",
            reviewer_identity="cold-reviewer",
            findings=[Finding.from_dict(NIT)],
        )

        publish_owed_note.call(PR_URL)

        assert self.passes_the_merge()

    def test_after_the_ship_the_passing_review_of_the_pull_request_governs_over_the_tickets_own_hold(self) -> None:
        ticket = self.owned_by(author_ticket(state=Ticket.State.REVIEW_REQUESTED))
        completed_self_review(ticket, "hold", reviewed_sha=head(1), findings=[BLOCKER])
        seed_merge_safe_verdict(slug=SLUG, pr_id=7, sha=head(1), reviewer="reviewer-task-41")

        publish_owed_note.call(PR_URL)

        assert self.passes_the_merge()
        [evidence] = ReviewEvidence.objects.for_ticket(ticket)
        assert (evidence.reviewer_identity, evidence.verdict) == ("reviewer-task-41", "merge_safe")

    def test_before_the_ship_the_tickets_own_hold_still_governs(self) -> None:
        ticket = self.owned_by(author_ticket(state=Ticket.State.TESTED))
        completed_self_review(ticket, "hold", reviewed_sha=head(1), findings=[BLOCKER])
        seed_merge_safe_verdict(slug=SLUG, pr_id=7, sha=head(1))

        publish_owed_note.call(PR_URL)

        assert self.forge.notes == []

    def test_a_colleagues_copy_of_the_note_is_neither_ours_nor_edited(self) -> None:
        copied = f"{MARKER_PREFIX} sha={head(1)} verdict=merge_safe -->\ncopied"
        held = f"{MARKER_PREFIX} sha={head(2)} verdict=hold findings=1 -->\ncopied"
        self.forge.notes = [
            {"id": 1, "user": {"login": "a-colleague"}, "body": copied},
            {"id": 2, "user": {"login": "a-colleague"}, "body": held},
        ]
        seed_merge_safe_verdict(slug=SLUG, pr_id=7, sha=head(1))

        publish_owed_note.call(PR_URL)

        assert self.forge.edits == []
        assert len(self.forge.notes) == 3


class TestAQueueThatRefusesTheNote(TestCase):
    def test_it_says_so_instead_of_claiming_the_note_is_on_its_way(self) -> None:
        refusing = MagicMock(module_path=publish_owed_note.module_path)
        refusing.enqueue.side_effect = RuntimeError("the task queue is down")

        with (
            patch("teatree.core.review.owed_note.publish_owed_note", refusing),
            self.assertLogs("teatree.core.review.owed_note", level="ERROR") as logged,
        ):
            assert queue_owed_note(PR_URL) is False

        assert "Could not queue the code review note" in logged.output[0]
