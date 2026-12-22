"""The author's own review keeps every nit for its fix; elsewhere a nit a post would refuse is a note."""

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import create_autospec, patch

from django.test import TestCase

from teatree.agents.review_envelope_nits import publish_nits_without_refusing, with_postable_nits
from teatree.core.backend_protocols import CodeHostBackend, PrOpenState
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE
from teatree.core.models import ReviewVerdict, Task, Ticket
from teatree.core.models.finding_standard import Finding
from teatree.core.review.nit_publish import nit_publication_status
from tests.factories import TicketFactory

if TYPE_CHECKING:
    from teatree.agents.result_schema import ReviewVerdictEnvelope
    from teatree.core.models.review_target import ReviewTarget
    from teatree.core.review.mr_outcome import OutcomeRecord

_PR_URL = "https://gitlab.com/acme/backend/-/merge_requests/7"
_UNPOSTABLE = {"severity": "minor", "kind": "nit", "summary": "This is missing a test", "file": "a.py", "line": 2}
_COLLEAGUE_MR = "https://gitlab.com/org/repo/-/merge_requests/7"
_HEAD = "b" * 40
_NIT = {"severity": "low", "kind": "nit", "summary": "Rename the helper.", "file": "a.py", "line": 3}


class TestTheAuthorsOwnReviewKeepsEveryNit(TestCase):
    def test_a_nit_a_post_would_refuse_stays_a_nit_only_on_the_authors_own_review(self) -> None:
        envelope = cast("ReviewVerdictEnvelope", {"findings": [_UNPOSTABLE]})
        target = cast("ReviewTarget", SimpleNamespace(pr_url=_PR_URL, head_sha="a" * 40))

        for role, kind in ((Ticket.Role.AUTHOR, "nit"), (Ticket.Role.REVIEWER, "note")):
            with self.subTest(role=role):
                task = cast("Task", SimpleNamespace(ticket=TicketFactory(role=role)))

                [finding] = with_postable_nits(envelope, task=task, ticket=None, target=target)["findings"]

                assert finding["kind"] == kind


class TestNitsOnAColleagueMergeRequestTheForgeDoesNotAnswerFor(TestCase):
    """The nits stay owed, the record names the retry that runs, and the owner hears why once."""

    def setUp(self) -> None:
        self.ticket = TicketFactory(role=Ticket.Role.REVIEWER, issue_url=_COLLEAGUE_MR)
        ReviewVerdict.objects.create(
            ticket=self.ticket,
            slug="org/repo",
            pr_id=7,
            reviewed_sha=_HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
            findings=[_NIT],
            blast_class="logic",
            gh_verify_result="green",
        )
        self.host = create_autospec(CodeHostBackend, instance=True)
        self.host.fetch_live_head_sha.return_value = _HEAD
        self.host.get_pr_open_state.return_value = PrOpenState.UNKNOWN
        self.provider = self.enterContext(patch("teatree.core.review.nit_publish.get_backend_provider"))
        self.provider.return_value.get_code_host_for_url.return_value = self.host
        self.enterContext(patch("teatree.core.review.nit_publish.get_overlay_for_ticket"))
        self.told: dict[str, str] = {}
        self.enterContext(patch("teatree.core.notify.notify_user", side_effect=self._deliver_once))

    def _deliver_once(self, text: str, *, idempotency_key: str, **_options: object) -> None:
        self.told.setdefault(idempotency_key, text)

    def _record(self) -> "OutcomeRecord":
        target = cast("ReviewTarget", SimpleNamespace(pr_url=_COLLEAGUE_MR, head_sha=_HEAD))
        return publish_nits_without_refusing(self.ticket, target, [Finding.from_dict(_NIT)])

    def test_an_unreadable_state_leaves_the_nits_owed_and_the_record_names_the_retry_that_runs(self) -> None:
        record = self._record()

        assert nit_publication_status(self.ticket, _HEAD) == "failed"
        assert record["state"] == "not_posted"
        assert "could not be read" in record["reason"]
        assert record["reason"].endswith("the review-done scan retries it while the review is recent"), record
        self.host.submit_pr_review.assert_not_called()

    def test_the_owner_is_told_once_that_the_state_cannot_be_read(self) -> None:
        self._record()
        self._record()

        assert [text.splitlines()[0] for text in self.told.values()] == [
            (
                f"Nits for org/repo#7 were NOT posted: the state of {_COLLEAGUE_MR} could not be read: "
                "nothing is posted on it until it reads open; "
                "the review-done scan retries it while the review is recent"
            )
        ]

    def test_a_missing_host_is_told_to_the_owner_once(self) -> None:
        self.provider.return_value.get_code_host_for_url.return_value = None

        self._record()
        self._record()

        assert len(self.told) == 1
        assert "host is unavailable" in next(iter(self.told.values()))

    def test_a_head_the_forge_does_not_name_is_told_to_the_owner_once(self) -> None:
        self.host.fetch_live_head_sha.return_value = HEAD_SHA_UNREADABLE

        self._record()
        self._record()

        assert len(self.told) == 1
        assert "head could not be read" in next(iter(self.told.values()))
        assert nit_publication_status(self.ticket, _HEAD) == "failed"
