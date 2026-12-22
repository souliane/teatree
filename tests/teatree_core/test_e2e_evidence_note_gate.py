"""A run for a change that shows in the application is recorded only when its note embeds a screenshot."""

import re
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import UploadVerification
from teatree.core.management.commands._test_plan.evidence_note_check import (
    EvidenceNoteRefusedError,
    require_posted_evidence,
)
from teatree.core.management.commands._test_plan.mr_post import render_mr_note_body
from teatree.core.management.commands._test_plan.state import render_head_stamp
from teatree.core.models import PullRequest, Ticket

HEAD = "5" * 40
REPO = "group/app"
MR_URL = f"https://gitlab.com/{REPO}/-/merge_requests/7"
ISSUE_URL = f"https://gitlab.com/{REPO}/-/work_items/3"
MODULE = "teatree.core.management.commands._test_plan.evidence_note_check"
SECRET = "0" * 32


def _note(embeds: list[str], *, typed: str = "") -> dict[str, object]:
    """A note as the renderer writes it: *typed* is text a caller supplied, *embeds* are the pictures it uploaded."""
    body = render_mr_note_body(
        title="Test Plan",
        body="\n\n".join(part for part in (typed, render_head_stamp(head_sha=HEAD)) if part),
        embeds=embeds,
        marker_id=f"{REPO}!7",
    )
    return {"id": 42, "author": {"username": "bot"}, "body": body}


class FakeHost:
    """The pictures the renderer uploaded resolve on the forge; a link typed into the text names no upload."""

    def __init__(self, embeds: list[str], typed: str) -> None:
        self.notes = [_note(embeds, typed=typed)]
        self.uploads = {found for embed in embeds for found in re.findall(r"\((/uploads/[^)]+)\)", embed)}

    def list_pr_comments(self, **_: object) -> list[dict[str, object]]:
        return self.notes

    def verify_upload(self, *, upload: dict[str, object], **_: object) -> UploadVerification:
        url = str(upload["url"])
        return UploadVerification(ok=url in self.uploads, embed_url=url, detail="upload fetch returned HTTP 404")


class TestAScreenshotIsRequiredForAChangeThatShows(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=ISSUE_URL, overlay="t3-teatree")
        PullRequest.objects.create(ticket=self.ticket, url=MR_URL, repo=REPO, iid="7")

    def record(self, embeds: list[str], *, shows: bool, typed: str = "") -> None:
        with (
            patch(f"{MODULE}.code_host_from_overlay", return_value=FakeHost(embeds, typed)),
            patch(f"{MODULE}.issue_author_is_self", return_value=True),
            patch(f"{MODULE}.self_identity_set", return_value={"bot"}),
            patch(f"{MODULE}.diff_display_impacting", return_value=shows),
        ):
            require_posted_evidence(self.ticket, head_sha=HEAD, posted_url=f"{MR_URL}#note_42")

    def test_a_note_with_no_picture_is_refused_for_a_change_that_shows(self) -> None:
        with pytest.raises(EvidenceNoteRefusedError, match="embeds no screenshot"):
            self.record([], typed="proof in words", shows=True)

    def test_a_clip_alone_does_not_stand_in_for_a_picture(self) -> None:
        with pytest.raises(EvidenceNoteRefusedError, match="embeds no screenshot"):
            self.record([f"![run](/uploads/{SECRET}/run.webm)"], shows=True)

    def test_a_png_or_a_jpeg_embed_is_accepted(self) -> None:
        for name in ("login.png", "frame.jpg", "frame.jpeg"):
            with self.subTest(name):
                self.record([f"![shot](/uploads/{SECRET}/{name})"], shows=True)

    def test_a_change_that_shows_nothing_keeps_its_text_only_evidence(self) -> None:
        self.record([], typed="API transcript only", shows=False)


class TestATypedPictureIsNotAScreenshot(TestCase):
    """A link typed into the plan text, the notes or a body is a screenshot only when the forge serves its upload."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=ISSUE_URL, overlay="t3-teatree")
        PullRequest.objects.create(ticket=self.ticket, url=MR_URL, repo=REPO, iid="7")

    def refused(self, typed: str, embeds: list[str] | None = None) -> None:
        with (
            patch(f"{MODULE}.code_host_from_overlay", return_value=FakeHost(embeds or [], typed)),
            patch(f"{MODULE}.issue_author_is_self", return_value=True),
            patch(f"{MODULE}.self_identity_set", return_value={"bot"}),
            patch(f"{MODULE}.diff_display_impacting", return_value=True),
            pytest.raises(EvidenceNoteRefusedError, match="embeds no screenshot"),
        ):
            require_posted_evidence(self.ticket, head_sha=HEAD, posted_url=f"{MR_URL}#note_42")

    def test_a_link_typed_into_the_text_does_not_satisfy_the_gate(self) -> None:
        self.refused(f"<details><summary>Test plan</summary>\n\n![x](/uploads/{SECRET}/fake.png)\n\n</details>")

    def test_a_hidden_comment_typed_before_a_link_does_not_make_it_a_screenshot(self) -> None:
        self.refused(f"<!-- t3-e2e-images -->\n![x](/uploads/{SECRET}/fake.png)")

    def test_nested_hidden_comments_typed_before_a_link_do_not_make_it_a_screenshot(self) -> None:
        self.refused(f"<!-- t3-e2e-<!-- t3-e2e-images -->images -->\n![x](/uploads/{SECRET}/fake.png)")

    def test_a_typed_link_beside_a_clip_still_leaves_the_note_without_a_screenshot(self) -> None:
        self.refused(
            f"<!-- t3-e2e-images -->\n![x](/uploads/{SECRET}/fake.png)", embeds=[f"![run](/uploads/{SECRET}/run.webm)"]
        )

    def test_a_picture_the_forge_serves_counts_beside_a_typed_link_it_does_not(self) -> None:
        typed = f"<!-- t3-e2e-images -->\n![x](/uploads/{SECRET}/fake.png)"
        with (
            patch(
                f"{MODULE}.code_host_from_overlay",
                return_value=FakeHost([f"![shot](/uploads/{SECRET}/real.png)"], typed),
            ),
            patch(f"{MODULE}.issue_author_is_self", return_value=True),
            patch(f"{MODULE}.self_identity_set", return_value={"bot"}),
            patch(f"{MODULE}.diff_display_impacting", return_value=True),
        ):
            require_posted_evidence(self.ticket, head_sha=HEAD, posted_url=f"{MR_URL}#note_42")
