from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.models import IncomingEvent
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY

_SLUG = "example-group/tooling/billingapi"
_MR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/97"
_REVIEW_BOT = "ExampleCodeReviewBot"
_BOT_NOTE_ID = 5004


def _unresolved_thread_opened_by(login: str) -> dict[str, object]:
    note = {
        "id": _BOT_NOTE_ID,
        "author": {"username": login},
        "body": "please fix",
        "system": False,
        "resolvable": True,
        "resolved": False,
    }
    return {"id": "thread-1", "individual_note": True, "notes": [note]}


class TestAReviewFindingIsAnOpenThreadAnyAccountButTheFactorySpokeLastIn(TestCase):
    def setUp(self) -> None:
        self.review = get_overlay(FACTORY_OVERLAY)
        host = MagicMock()
        host.get_repo.return_value = {"id": 1}
        host.list_pr_discussions.return_value = [_unresolved_thread_opened_by(_REVIEW_BOT)]
        self.scanner = MyPrsScanner(host=host, identities=("the-owner",))

    def test_a_colleagues_review_bot_note_is_a_finding_through_the_overlay(self) -> None:
        assert self.scanner._gitlab_review_activity(_MR_URL) == (1, _BOT_NOTE_ID)

    def test_core_counts_that_note_the_same_when_no_overlay_answers(self) -> None:
        with patch.object(self.review, "open_thread_activity", None):
            assert self.scanner._gitlab_review_activity(_MR_URL) == (1, _BOT_NOTE_ID)


class TestAGitLabNoteFromAutomationIsNotRouted(TestCase):
    def setUp(self) -> None:
        self.review = get_overlay(FACTORY_OVERLAY)
        self.event = IncomingEvent.objects.create(
            source=IncomingEvent.Source.GITLAB,
            idempotency_key="gitlab:review-helper-note",
            actor=_REVIEW_BOT,
            channel_ref=_SLUG,
            body="urgent: the pipeline is broken",
            payload_json={"object_kind": "note", "project": {"web_url": f"https://gitlab.com/{_SLUG}"}},
        )
        executed = patch.object(IncomingEventsScanner, "_execute", return_value=None)
        self.execute = self.enterContext(executed)

    def test_a_note_the_overlay_knows_is_automation_starts_no_work(self) -> None:
        IncomingEventsScanner()._handle(self.event)

        self.execute.assert_not_called()

    def test_core_routes_that_note_when_no_overlay_answers(self) -> None:
        with patch.object(self.review, "admits_incoming_event", None):
            IncomingEventsScanner()._handle(self.event)

        self.execute.assert_called_once()


class TestAGitHubCommentFromAutomationIsNotRouted(TestCase):
    def test_a_comment_from_a_bot_account_starts_no_work(self) -> None:
        event = IncomingEvent.objects.create(
            source=IncomingEvent.Source.GITHUB,
            idempotency_key="github:delivery-bot-comment",
            actor=_REVIEW_BOT,
            channel_ref="acme/widget",
            event_name="issue_comment",
            body="urgent: the pipeline is broken",
            payload_json={
                "action": "created",
                "repository": {"full_name": "acme/widget", "html_url": "https://github.com/acme/widget"},
                "comment": {"id": 7001, "user": {"login": _REVIEW_BOT, "type": "Bot"}},
            },
        )
        with patch.object(IncomingEventsScanner, "_execute", return_value=None) as execute:
            IncomingEventsScanner()._handle(event)

        execute.assert_not_called()
