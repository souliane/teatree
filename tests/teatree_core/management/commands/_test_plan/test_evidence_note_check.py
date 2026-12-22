"""``lifecycle record-e2e-run`` reads the posted note before it records a run as published."""

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.config.discovery import BUILT_IN_OVERLAY
from teatree.core.models import E2eMandatoryRun, PullRequest, Ticket
from tests._evidence_note_forge import EvidenceNote, NoteForge, note_forge

_SHA = "5" * 40
_OTHER_SHA = "6" * 40
_SPEC = "e2e/widget.spec.ts"
_REPO = "acme/frontend"
_MR_URL = f"https://gitlab.com/{_REPO}/-/merge_requests/7"
_ISSUE_URL = f"https://gitlab.com/{_REPO}/-/work_items/3"
_MR_NOTE = f"{_MR_URL}#note_42"
_ISSUE_NOTE = f"{_ISSUE_URL}#note_43"
_LIFECYCLE = "teatree.core.management.commands.lifecycle"

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


class TestThePostedNoteIsReadBeforeTheRunCounts(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=_ISSUE_URL, overlay=BUILT_IN_OVERLAY.name)
        PullRequest.objects.create(ticket=self.ticket, url=_MR_URL, repo=_REPO, iid="7")

    def _record(self, forge: NoteForge | None, *, posted_url: str = _MR_NOTE, result: str = "green") -> None:
        with note_forge(forge):
            call_command(
                "lifecycle",
                "record-e2e-run",
                str(self.ticket.pk),
                "--spec",
                _SPEC,
                "--result",
                result,
                "--head-sha",
                _SHA,
                "--posted-url",
                posted_url,
                "--target",
                "local",
            )

    def _refused(self, forge: NoteForge | None, *, posted_url: str = _MR_NOTE) -> None:
        with pytest.raises(SystemExit) as refusal:
            self._record(forge, posted_url=posted_url)
        assert refusal.value.code == 1
        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()

    def test_our_note_on_the_tickets_merge_request_naming_the_head_counts(self) -> None:
        forge = NoteForge(pr_notes=[EvidenceNote(42, head_sha=_SHA).raw()])
        self._record(forge)

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is True
        assert forge.read == [f"{_REPO}!7"]

    def test_our_note_on_the_tickets_issue_naming_the_head_counts(self) -> None:
        forge = NoteForge(issue_notes=[EvidenceNote(43, head_sha=_SHA, marker=_ISSUE_URL).raw()])
        self._record(forge, posted_url=_ISSUE_NOTE)

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is True
        assert forge.read == [_ISSUE_URL]

    def test_a_note_on_another_merge_request_is_refused_unread(self) -> None:
        forge = NoteForge(pr_notes=[EvidenceNote(42, head_sha=_SHA).raw()])
        self._refused(forge, posted_url=f"https://gitlab.com/{_REPO}/-/merge_requests/8#note_42")

        assert forge.read == []

    def test_a_note_on_another_project_or_host_is_refused_unread(self) -> None:
        forge = NoteForge(pr_notes=[EvidenceNote(42, head_sha=_SHA).raw()])
        for elsewhere in (
            "https://gitlab.com/acme/other/-/merge_requests/7#note_42",
            "https://example.com/acme/frontend/-/merge_requests/7#note_42",
        ):
            with self.subTest(posted_url=elsewhere):
                self._refused(forge, posted_url=elsewhere)

        assert forge.read == []

    def test_a_note_id_the_merge_request_does_not_hold_is_refused(self) -> None:
        self._refused(NoteForge(pr_notes=[EvidenceNote(41, head_sha=_SHA).raw()]))

    def test_a_padded_link_to_a_note_the_merge_request_does_not_hold_is_refused(self) -> None:
        for padded in (f" {_MR_NOTE}", f"{_MR_NOTE} ", f"\t{_MR_NOTE}\n"):
            self._refused(NoteForge(pr_notes=[EvidenceNote(41, head_sha=_SHA).raw()]), posted_url=padded)

    def test_a_padded_link_to_our_note_is_read_back_before_it_counts(self) -> None:
        forge = NoteForge(pr_notes=[EvidenceNote(42, head_sha=_SHA).raw()])
        self._record(forge, posted_url=f"  {_MR_NOTE} ")

        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is True
        assert forge.read == [f"{_REPO}!7"]

    def test_a_note_that_is_not_an_evidence_post_is_refused(self) -> None:
        self._refused(NoteForge(pr_notes=[EvidenceNote(42, head_sha=_SHA, marker="").raw()]))

    def test_a_note_someone_else_wrote_is_refused(self) -> None:
        self._refused(NoteForge(pr_notes=[EvidenceNote(42, head_sha=_SHA, author="colleague").raw()]))

    def test_a_note_that_names_another_commit_is_refused(self) -> None:
        self._refused(NoteForge(pr_notes=[EvidenceNote(42, head_sha=_OTHER_SHA).raw()]))

    def test_a_note_that_cannot_be_read_is_refused(self) -> None:
        self._refused(NoteForge(error=RuntimeError("forge down")))

    def test_a_note_link_with_no_code_host_to_read_it_is_refused(self) -> None:
        self._refused(None)

    def test_a_red_run_that_links_a_note_is_checked_the_same_way(self) -> None:
        with pytest.raises(SystemExit):
            self._record(NoteForge(pr_notes=[EvidenceNote(42, head_sha=_OTHER_SHA).raw()]), result="red")

        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()

    def test_a_run_without_a_note_link_is_recorded_unpublished_and_reads_nothing(self) -> None:
        forge = NoteForge()
        self._record(forge, posted_url="")

        assert E2eMandatoryRun.objects.get(ticket=self.ticket).evidence_published is False
        assert forge.read == []
