from unittest.mock import patch

from teatree.cli.review.batch_post import InlineNote
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests.teatree_cli.test_live_review_comments import _ANCHOR, _MR, _NOTE, _OTHER_NOTE, _OWNER, _REPO, _ReviewCase


class _LiveCommentsCase(_ReviewCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.cli.review.default_draft.notify_draft_created"))
        self.review = get_overlay(FACTORY_OVERLAY)

    def without_the_hook(self):
        return patch.object(self.review, "live_comments", None)

    def an_inline_finding_is_already_published(self) -> None:
        self.forge.open_discussion(_OWNER, file=_ANCHOR["file"], line=_ANCHOR["line"])


class TestAPostedCommentIsLiveWhenTheOverlayAnswersAndADraftWhenNoneDoes(_LiveCommentsCase):
    def test_a_comment_posted_without_a_flag_stays_a_draft_when_no_overlay_answers(self) -> None:
        with self.without_the_hook():
            message, code = self.service.post_comment(_REPO, _MR, _NOTE)

        assert code == 0, message
        assert (self.forge.drafts, self.forge.live) == ([_NOTE], [])

    def test_a_batch_posted_without_a_flag_stays_drafts_when_no_overlay_answers(self) -> None:
        notes = (InlineNote(note=_NOTE), InlineNote(note=_OTHER_NOTE))
        with self.without_the_hook():
            message, code = self.service.post_comments(_REPO, _MR, notes)

        assert code == 0, message
        assert (self.forge.drafts, self.forge.live) == ([_NOTE, _OTHER_NOTE], [])


class TestAGeneralNoteAfterPublishedInlineFindingsStaysInline(_LiveCommentsCase):
    def test_it_is_refused_naming_the_published_findings(self) -> None:
        self.an_inline_finding_is_already_published()

        message, code = self.service.post_comment(_REPO, _MR, _NOTE)

        assert code == 1
        assert "this MR already has 1 inline finding(s)" in message
        assert self.forge.live == self.forge.drafts == []

    def test_it_is_refused_when_the_published_findings_cannot_be_read(self) -> None:
        with patch.object(self.forge, "get_json_paginated", side_effect=ConnectionError("offline")):
            message, code = self.service.post_comment(_REPO, _MR, _NOTE)

        assert code == 1
        assert "inline findings already published on this MR could not be read" in message

    def test_core_also_counts_published_findings_when_no_overlay_answers(self) -> None:
        self.an_inline_finding_is_already_published()
        with self.without_the_hook():
            message, code = self.service.post_comment(_REPO, _MR, _NOTE)

        assert code == 1, message
        assert "this MR already has 1 inline finding(s)" in message
        assert self.forge.drafts == self.forge.live == []


class TestABatchKeepsAGeneralNoteAwayFromItsInlineFindings(_LiveCommentsCase):
    def batch(self) -> tuple[InlineNote, ...]:
        return (InlineNote(note=_NOTE, file=_ANCHOR["file"], line=_ANCHOR["line"]), InlineNote(note=_OTHER_NOTE))

    def test_the_general_note_is_refused_before_anything_is_published(self) -> None:
        message, code = self.service.post_comments(_REPO, _MR, self.batch())

        assert code == 1
        assert "Refusing the batch — comment 2: this batch anchors 1 finding(s) inline" in message
        assert self.forge.live == self.forge.drafts == []


class TestCoreRefusesAGeneralNoteBesideInlineFindingsWithoutAnOverlay(_LiveCommentsCase):
    egress = "allow"

    def test_a_live_batch_is_refused_before_anything_is_published(self) -> None:
        self.assert_batch_refused(live=True)

    def test_a_draft_batch_is_refused_before_anything_is_posted(self) -> None:
        self.assert_batch_refused(live=False)

    def assert_batch_refused(self, *, live: bool) -> None:
        batch = (InlineNote(note=_OTHER_NOTE), InlineNote(note=_NOTE, file=_ANCHOR["file"], line=_ANCHOR["line"]))
        with self.without_the_hook():
            message, code = self.service.post_comments(_REPO, _MR, batch, live=live)

        assert code == 1, message
        assert "Refusing the batch — comment 1: this batch anchors 1 finding(s) inline" in message
        assert self.forge.live == self.forge.drafts == []
