"""The factory posts its pre-open self-review on its own MR once per head, right after the MR opens."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from django.tasks import task_backends
from django.test import TestCase
from django.utils import timezone

from teatree.core.egress_transport import suppress_on_behalf_egress
from teatree.core.gates.review_request_state_gate import check_reviewed_state
from teatree.core.models import PullRequest, ReviewEvidence, Task, TaskAttempt, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.review_checkout import gate_review_reason
from teatree.core.models.task_phase_disposition import advance_self_reviewed_ticket
from teatree.core.publishing.egress_observer import EgressAttempt, observe_on_behalf_egress
from teatree.core.review.self_review_note import (
    MARKER_PREFIX,
    NOTE_LOOK_DELAYS,
    SELF_REVIEW_NOTES_WRITE,
    NoteTarget,
    NoteWrite,
    SelfReviewNote,
    SelfReviewNoteError,
    _enqueue_publish,
    publish_after_open,
    publish_self_review_note,
    queue_unrecorded_note,
    retry_self_review_note,
    write_review_note,
)
from teatree.deployment_mode import MODE_SETTING
from tests._send_gate import allow_forge_repos
from tests.teatree_core._self_review_helpers import (
    author_ticket,
    completed_self_review,
    completed_self_review_of_repos,
    head,
    self_review_result,
)
from tests.teatree_core.conftest import seed_merge_safe_verdict

SLUG = "acme/backend"
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/7"

FORGE_SEAM = "teatree.core.review.self_review_note._code_host"
BLOCKER = {"severity": "blocker", "summary": "the retry never stops", "file": "src/b.py", "line": 9}
CHATTER = {
    "severity": "minor",
    "kind": "nit",
    "summary": "@someone asked to rename this",
    "file": "src/c.py",
    "line": 2,
}
SCREENED = {
    "severity": "minor",
    "kind": "nit",
    "summary": "example wording: hard-coded credential in the upload helper",
    "file": "src/upload.py",
}
PLAN_ROW = {
    "severity": "major",
    "kind": "blocking",
    "basis": "rubric_row",
    "summary": "Acceptance criterion #2 is graded FAIL. Criterion: the plan names every migration.",
}
TABLE_HEADER = "| Severity |"


def standing_hold_note(at: str) -> str:
    """A hold note as the forge still shows it from before holds stayed off the merge request."""
    return (
        f"{MARKER_PREFIX} sha={at} verdict=hold findings=ab12cd34ef56 -->\n**Code review: hold** at `{at[:12]}`\n\n"
        f"{TABLE_HEADER} Location | Finding |\n| --- | --- | --- |\n| blocker | src/b.py:9 | the retry never stops |"
    )


NIT = {
    "severity": "minor",
    "kind": "nit",
    "summary": "name the helper after what it returns",
    "file": "src/a.py",
    "line": 3,
}


class _Forge:
    """The forge writer that opened the MR: its notes, its live head, and an optional refusal."""

    def __init__(
        self, live_head: str, *, refuse_post: bool = False, unreadable_notes: bool = False, answer_error: bool = False
    ) -> None:
        self.live_head = live_head
        self.notes: list[dict[str, object]] = []
        self.edits: list[int] = []
        self.refuse_post = refuse_post
        self.unreadable_notes = unreadable_notes
        self.answer_error = answer_error

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self.live_head

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        if self.unreadable_notes:
            msg = "notes endpoint answered 502"
            raise OSError(msg)
        return list(self.notes)

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> dict[str, object]:
        if self.refuse_post:
            msg = "write refused"
            raise OSError(msg)
        if self.answer_error:
            return {"error": "Unprocessable Entity"}
        self.notes.append({"id": len(self.notes) + 1, "body": body})
        return {"id": len(self.notes)}

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> dict[str, object]:
        if self.refuse_post:
            msg = "write refused"
            raise OSError(msg)
        if self.answer_error:
            return {"error": "Unprocessable Entity"}
        [note] = [note for note in self.notes if note.get("id") == comment_id]
        note["body"] = body
        self.edits.append(comment_id)
        return {"id": comment_id}


class TestPublishSelfReviewNote(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(SLUG)
        self.ticket = author_ticket(state=Ticket.State.REVIEW_REQUESTED)

    def test_the_note_is_posted_once_with_the_verdict_only(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1)[:9])
        forge = _Forge(head(1))

        publish_self_review_note(self.ticket, PR_URL, host=forge)
        second = publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        body = str(note["body"])
        assert f"{MARKER_PREFIX} sha={head(1)} verdict=merge_safe -->" in body
        assert "**Code review: merge_safe**" in body
        assert len(body.splitlines()) == 2
        assert "already present" in second

    def test_after_the_mr_opened_a_review_that_named_a_nit_still_posts_its_verdict_only(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1), findings=[NIT])
        forge = _Forge(head(1))

        publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        assert str(NIT["summary"]) not in str(note["body"])
        assert not self.ticket.tasks.filter(phase="coding").exists()

    def test_it_records_the_evidence_the_review_request_needs(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        assert "no recorded review-evidence" in check_reviewed_state(self.ticket)

        publish_self_review_note(self.ticket, PR_URL, host=_Forge(head(1)))

        [evidence] = ReviewEvidence.objects.for_ticket(self.ticket)
        assert (evidence.kind, evidence.head_sha, evidence.verdict) == ("cold_review", head(1), "merge_safe")
        assert check_reviewed_state(self.ticket) == ""

    def test_a_review_note_only_uses_the_head_reviewed_for_its_repository(self) -> None:
        sibling = "acme/frontend"
        self.ticket.repos = [sibling, SLUG]
        self.ticket.save(update_fields=["repos"])
        sibling_head, reviewed_head = head(1), head(2)
        completed_self_review_of_repos(self.ticket, {sibling: sibling_head, SLUG: reviewed_head})
        forge = _Forge(sibling_head)

        publish_self_review_note(self.ticket, PR_URL, host=forge)

        assert forge.notes == []
        assert not ReviewEvidence.objects.for_ticket(self.ticket).exists()

        forge.live_head = reviewed_head
        publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        assert f"sha={reviewed_head} verdict=merge_safe" in str(note["body"])
        [evidence] = ReviewEvidence.objects.for_ticket(self.ticket)
        assert (evidence.repos, evidence.head_sha) == ([SLUG], reviewed_head)

    def test_a_new_head_gets_its_own_note(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        forge = _Forge(head(1))
        publish_self_review_note(self.ticket, PR_URL, host=forge)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(2))
        forge.live_head = head(2)

        publish_self_review_note(self.ticket, PR_URL, host=forge)

        assert [f"sha={head(1)}" in str(n["body"]) for n in forge.notes] == [True, False]
        assert f"sha={head(2)}" in str(forge.notes[1]["body"])
        assert ReviewEvidence.objects.for_ticket(self.ticket).count() == 2

    def test_two_reviewed_repositories_at_the_same_commit_each_record_evidence(self) -> None:
        sibling = "acme/frontend"
        sibling_url = f"https://gitlab.com/{sibling}/-/merge_requests/8"
        allow_forge_repos(SLUG, sibling)
        self.ticket.repos = [SLUG, sibling]
        self.ticket.save(update_fields=["repos"])
        reviewed_head = head(1)
        completed_self_review_of_repos(self.ticket, {SLUG: reviewed_head, sibling: reviewed_head})
        forge = _Forge(reviewed_head)
        sibling_forge = _Forge(reviewed_head)

        publish_self_review_note(self.ticket, PR_URL, host=forge)
        publish_self_review_note(self.ticket, sibling_url, host=sibling_forge)
        publish_self_review_note(self.ticket, sibling_url, host=sibling_forge)

        assert len(forge.notes) == len(sibling_forge.notes) == 1
        evidence = ReviewEvidence.objects.for_ticket(self.ticket).values_list("head_sha", "repos")
        assert sorted(evidence) == [(reviewed_head, [SLUG]), (reviewed_head, [sibling])]

    def test_a_review_naming_only_the_sibling_repository_cannot_publish_here(self) -> None:
        sibling = "acme/frontend"
        self.ticket.repos = [SLUG, sibling]
        self.ticket.save(update_fields=["repos"])
        reviewed_head = head(1)
        completed_self_review_of_repos(self.ticket, {sibling: reviewed_head})
        forge = _Forge(reviewed_head)

        outcome = publish_self_review_note(self.ticket, PR_URL, host=forge)

        assert "nothing posted" in outcome
        assert forge.notes == []
        assert not ReviewEvidence.objects.for_ticket(self.ticket).exists()

    def test_a_receipt_for_a_sibling_repository_does_not_stop_the_note_retry(self) -> None:
        sibling = "acme/frontend"
        allow_forge_repos(SLUG, sibling)
        self.ticket.repos = [SLUG, sibling]
        self.ticket.save(update_fields=["repos"])
        reviewed_head = head(1)
        completed_self_review_of_repos(self.ticket, {SLUG: reviewed_head, sibling: reviewed_head})
        publish_self_review_note(self.ticket, PR_URL, host=_Forge(reviewed_head))

        with self.captureOnCommitCallbacks() as callbacks:
            queue_unrecorded_note(self.ticket, reviewed_head, repo=SLUG)
            queue_unrecorded_note(self.ticket, reviewed_head, repo=sibling)

        assert len(callbacks) == 1

    def test_a_passing_review_of_a_new_head_takes_over_the_standing_hold_note(self) -> None:
        forge = _Forge(head(1))
        forge.notes.append({"id": 1, "body": standing_hold_note(head(1))})
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(2))
        forge.live_head = head(2)

        publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        assert f"sha={head(2)} verdict=merge_safe" in str(note["body"])

    def test_an_unverified_review_of_the_live_head_leaves_its_passing_note_standing(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        forge = _Forge(head(1))
        publish_self_review_note(self.ticket, PR_URL, host=forge)
        completed_self_review(self.ticket, "unverified", reviewed_sha=head(1))

        publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        assert f"sha={head(1)} verdict=merge_safe" in str(note["body"])

    def test_a_held_review_of_the_live_head_posts_nothing_and_records_no_evidence(self) -> None:
        completed_self_review(self.ticket, "hold", reviewed_sha=head(1), findings=[BLOCKER, PLAN_ROW])
        forge = _Forge(head(1))

        outcome = publish_self_review_note(self.ticket, PR_URL, host=forge)

        assert forge.notes == []
        assert "kept off the merge request" in outcome
        assert not ReviewEvidence.objects.for_ticket(self.ticket).exists()

    def test_a_held_review_retires_the_passing_note_of_the_head_it_holds(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        forge = _Forge(head(1))
        publish_self_review_note(self.ticket, PR_URL, host=forge)
        completed_self_review(self.ticket, "hold", reviewed_sha=head(1), findings=[BLOCKER])

        outcome = publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        assert "retired" in outcome
        assert "merge_safe" not in str(note["body"])
        assert "replaced by a later review" in str(note["body"])

    def test_no_self_review_of_the_live_head_posts_nothing(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        forge = _Forge(head(2))

        outcome = publish_self_review_note(self.ticket, PR_URL, host=forge)

        assert "nothing posted" in outcome
        assert forge.notes == []
        assert not ReviewEvidence.objects.for_ticket(self.ticket).exists()

    def test_unreadable_notes_refuse_rather_than_risk_a_duplicate(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        forge = _Forge(head(1), unreadable_notes=True)

        with pytest.raises(SelfReviewNoteError):
            publish_self_review_note(self.ticket, PR_URL, host=forge)

        assert forge.notes == []

    def test_a_forge_answer_naming_an_error_is_not_read_as_posted(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))

        with pytest.raises(SelfReviewNoteError, match="Unprocessable"):
            publish_self_review_note(self.ticket, PR_URL, host=_Forge(head(1), answer_error=True))

        assert not ReviewEvidence.objects.for_ticket(self.ticket).exists()

    def test_no_code_host_for_the_mr_is_a_loud_failure(self) -> None:
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))

        with (
            patch("teatree.core.review.self_review_note.code_host_from_overlay", return_value=None),
            pytest.raises(SelfReviewNoteError, match="no code host"),
        ):
            publish_self_review_note(self.ticket, PR_URL)


class TestOneNotePerHead(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(SLUG)
        self.forge = _Forge(head(1))

    def _post(self, at: str = "") -> NoteWrite:
        return SelfReviewNote(at or head(1)).post_once(self.forge, slug=SLUG, pr_id=7, pr_url=PR_URL)

    def test_the_same_review_at_one_head_posts_once(self) -> None:
        assert self._post() is NoteWrite.POSTED
        assert self._post() is NoteWrite.PRESENT

        assert len(self.forge.notes) == 1

    def test_a_note_from_before_the_marker_named_the_verdict_is_this_heads_note(self) -> None:
        self.forge.notes.append(
            {"id": 1, "body": f"{MARKER_PREFIX} sha={head(1)} -->\n**Self-review: merge_safe** at `{head(1)[:12]}`"}
        )

        assert self._post() is NoteWrite.PRESENT

        assert self.forge.edits == []

    def test_a_note_deleted_by_a_person_is_posted_again(self) -> None:
        self._post()
        self.forge.notes.clear()

        assert self._post() is NoteWrite.POSTED

        assert len(self.forge.notes) == 1

    def test_a_note_that_quotes_the_marker_is_never_edited(self) -> None:
        quoted = f"see {standing_hold_note(head(1))}"
        self.forge.notes.append({"id": 1, "body": quoted})

        assert self._post() is NoteWrite.POSTED
        assert self._held() is NoteWrite.RETIRED

        assert self.forge.notes[0]["body"] == quoted
        assert self.forge.edits == [2]

    def test_a_head_note_listed_without_an_id_is_refused_not_duplicated(self) -> None:
        self.forge.notes.append({"body": standing_hold_note(head(1))})

        with pytest.raises(SelfReviewNoteError, match="without an id"):
            self._post()

        assert len(self.forge.notes) == 1
        assert self.forge.edits == []

    def test_with_two_notes_at_one_head_the_first_is_edited(self) -> None:
        self.forge.notes += [
            {"id": 2, "body": standing_hold_note(head(1))},
            {"id": 1, "body": f"{MARKER_PREFIX} sha={head(1)} verdict=superseded -->\nreplaced"},
        ]

        assert self._post() is NoteWrite.UPDATED

        assert self.forge.edits == [1, 2]
        assert len(self.forge.notes) == 2

    def test_a_refused_edit_is_a_loud_failure(self) -> None:
        self.forge.notes.append({"id": 1, "body": standing_hold_note(head(1))})
        self.forge.refuse_post = True

        with pytest.raises(SelfReviewNoteError, match="refused the code review note edit"):
            self._post()

        assert "**Code review: hold**" in str(self.forge.notes[0]["body"])

    def _held(self, at: str = "") -> NoteWrite:
        return write_review_note(NoteTarget(self.forge, SLUG, 7, PR_URL), head=at or head(1), verdict="hold")

    def test_a_hold_posts_no_note(self) -> None:
        assert self._held() is NoteWrite.KEPT_OFF

        assert self.forge.notes == []

    def test_a_hold_retires_the_hold_notes_of_every_earlier_head_once(self) -> None:
        self.forge.notes += [
            {"id": 1, "body": standing_hold_note(head(1))},
            {"id": 2, "body": standing_hold_note(head(2))},
            {"id": 3, "body": SelfReviewNote(head(2)).render()},
            {"id": 4, "body": "a colleague's own comment"},
        ]

        assert self._held(head(3)) is NoteWrite.RETIRED
        assert self._held(head(3)) is NoteWrite.KEPT_OFF

        assert self.forge.edits == [1, 2]
        bodies = [str(note["body"]) for note in self.forge.notes]
        assert all("replaced by a later review" in body and "hold" not in body for body in bodies[:2])
        assert all(TABLE_HEADER not in body and str(BLOCKER["summary"]) not in body for body in bodies)
        assert bodies[2] == SelfReviewNote(head(2)).render()

    def test_unreadable_notes_under_a_hold_are_a_loud_failure(self) -> None:
        self.forge.unreadable_notes = True

        with pytest.raises(SelfReviewNoteError, match="no earlier code review note is retired"):
            self._held()


class TestNoNoteTextCarriesWhatOnlyTheFactoryReads(TestCase):
    """Every text the note module can write: the passing line and the retiring line, in either mode."""

    def setUp(self) -> None:
        allow_forge_repos(SLUG)

    def _every_written_text(self) -> list[str]:
        forge = _Forge(head(1))
        forge.notes.append({"id": 1, "body": standing_hold_note(head(1))})
        where = NoteTarget(forge, SLUG, 7, PR_URL)
        write_review_note(where, head=head(2), verdict="hold")
        retired = str(forge.notes[0]["body"])
        write_review_note(where, head=head(2), verdict="merge_safe")
        return [retired, *(str(note["body"]) for note in forge.notes)]

    def test_no_text_carries_a_criterion_a_row_or_a_word_that_names_the_machinery(self) -> None:
        for mode in ("personal", "company"):
            with patch.dict(os.environ, {MODE_SETTING: mode}):
                texts = self._every_written_text()
            for text in texts:
                visible = text.partition("-->")[2].casefold()
                assert visible.strip()
                assert "|" not in visible
                assert not {"owner", "factory", "agent", "criterion", "rubric", "plan"} & set(visible.split())
                assert str(PLAN_ROW["summary"]).casefold() not in visible
                assert len(text.splitlines()) == 2

    def test_a_passing_review_that_named_nits_shows_its_verdict_only(self) -> None:
        ticket = author_ticket(state=Ticket.State.REVIEW_REQUESTED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(1), findings=[NIT, CHATTER, SCREENED])
        forge = _Forge(head(1))

        publish_self_review_note(ticket, PR_URL, host=forge)

        [note] = forge.notes
        assert len(str(note["body"]).splitlines()) == 2


class TestPublishAfterOpen(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(SLUG)
        self.ticket = author_ticket(state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.record_opened(ticket=self.ticket, url=PR_URL, overlay=self.ticket.overlay)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        self.results = task_backends["default"].results
        self.results.clear()

    def test_a_refused_post_never_raises_and_leaves_a_retry_task(self) -> None:
        forge = _Forge(head(1), refuse_post=True)

        with patch(FORGE_SEAM, return_value=forge):
            publish_after_open(self.ticket.pk)

        [retry] = self.results
        assert retry.task.name == "retry_self_review_note"
        assert retry.args == [self.ticket.pk, PR_URL]

    def test_the_queued_retry_posts_the_note(self) -> None:
        forge = _Forge(head(1))

        with patch(FORGE_SEAM, return_value=forge):
            retry_self_review_note.call(self.ticket.pk, PR_URL)

        assert len(forge.notes) == 1

    def test_a_retry_that_cannot_be_queued_is_logged_and_never_raised(self) -> None:
        with (
            patch(FORGE_SEAM, return_value=_Forge(head(1), refuse_post=True)),
            patch(
                "teatree.core.review.self_review_note.retry_self_review_note",
                MagicMock(enqueue=MagicMock(side_effect=RuntimeError("queue unavailable"))),
            ),
            self.assertLogs("teatree.core.review.self_review_note", level="ERROR") as logged,
        ):
            publish_after_open(self.ticket.pk)

        assert any("Could not queue" in line for line in logged.output)

    def test_the_opened_mr_queues_the_note_for_the_worker_once_it_commits(self) -> None:
        forge = _Forge(head(1))
        self.ticket.state = Ticket.State.PR_OPENED
        self.ticket.save()

        with patch(FORGE_SEAM, return_value=forge), self.captureOnCommitCallbacks(execute=True):
            self.ticket.release_opened_mr()
            self.ticket.save()

        assert forge.notes == []
        [queued] = self.results
        assert (queued.task.name, queued.args) == ("publish_self_review_notes", [self.ticket.pk])
        with patch(FORGE_SEAM, return_value=forge):
            queued.task.call(*queued.args)
        assert len(forge.notes) == 1

    def test_a_publish_that_cannot_be_queued_runs_in_the_committing_process(self) -> None:
        forge = _Forge(head(1))
        self.ticket.state = Ticket.State.PR_OPENED
        self.ticket.save()

        with (
            patch(FORGE_SEAM, return_value=forge),
            patch(
                "teatree.core.review.self_review_note.publish_self_review_notes",
                MagicMock(enqueue=MagicMock(side_effect=RuntimeError("queue unavailable"))),
            ),
            self.assertLogs("teatree.core.review.self_review_note", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.ticket.release_opened_mr()
            self.ticket.save()

        assert len(forge.notes) == 1


class TestAHeadNoReviewJudgedIsFollowedUp(TestCase):
    def setUp(self) -> None:
        allow_forge_repos(SLUG)
        self.ticket = author_ticket(state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.record_opened(ticket=self.ticket, url=PR_URL, overlay=self.ticket.overlay)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(1))
        self.results = task_backends["default"].results
        self.results.clear()

    def test_it_queues_the_review_of_the_live_head_and_a_later_look(self) -> None:
        outcome = publish_self_review_note(self.ticket, PR_URL, host=_Forge(head(2)))

        review = self.ticket.tasks.get(execution_reason__contains=gate_review_reason(head(2), SLUG))
        assert review.status == Task.Status.PENDING
        review.claim(claimed_by="worker-1")
        review.refresh_from_db()
        assert review.status == Task.Status.CLAIMED
        [look] = self.results
        assert look.args == [self.ticket.pk, PR_URL, 1, ""]
        assert look.task.run_after is not None
        assert f"look 1 of {len(NOTE_LOOK_DELAYS)}" in outcome

    def test_the_review_queued_on_an_opened_mr_is_claimable(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.PR_OPENED)
        self.ticket.refresh_from_db()

        publish_self_review_note(self.ticket, PR_URL, host=_Forge(head(2)))

        review = self.ticket.tasks.get(execution_reason__contains=gate_review_reason(head(2), SLUG))
        review.claim(claimed_by="worker-1")
        review.refresh_from_db()
        assert review.status == Task.Status.CLAIMED

    def test_the_later_look_posts_the_note_once_the_review_landed(self) -> None:
        forge = _Forge(head(2))
        publish_self_review_note(self.ticket, PR_URL, host=forge)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(2))

        with patch(FORGE_SEAM, return_value=forge):
            retry_self_review_note.call(self.ticket.pk, PR_URL, 1, "")

        assert [f"sha={head(2)}" in str(note["body"]) for note in forge.notes] == [True]
        assert ReviewEvidence.objects.for_ticket(self.ticket).filter(head_sha=head(2)).exists()
        assert len(self.results) == 1

    def test_a_review_that_finishes_after_the_last_look_still_gets_its_note(self) -> None:
        forge = _Forge(head(2))
        publish_self_review_note(self.ticket, PR_URL, host=forge)
        [review] = self.ticket.tasks.filter(execution_reason__contains=gate_review_reason(head(2), SLUG))
        Task.objects.filter(pk=review.pk).update(status=Task.Status.COMPLETED)
        TaskAttempt.objects.create(
            task=review,
            ended_at=timezone.now(),
            exit_code=0,
            result=self_review_result("merge_safe", reviewed_sha=head(2)),
        )
        review.refresh_from_db()

        self.results.clear()
        with patch(FORGE_SEAM, return_value=forge), self.captureOnCommitCallbacks(execute=True):
            assert advance_self_reviewed_ticket(review, self.ticket) is False
        [queued] = self.results
        with patch(FORGE_SEAM, return_value=forge):
            queued.task.call(*queued.args)

        assert [f"sha={head(2)}" in str(note["body"]) for note in forge.notes] == [True]
        assert ReviewEvidence.objects.for_ticket(self.ticket).filter(head_sha=head(2)).exists()

    def test_a_delayed_look_waits_for_the_review_armed_on_the_mr_and_queues_no_second_review_of_its_head(self) -> None:
        forge = _Forge(head(2))
        armed = AutoReviewDispatch.enqueue(
            slug=SLUG, pr_id=7, head_sha=head(2), pr_url=PR_URL, overlay=self.ticket.overlay
        )
        assert armed is not None

        with patch(FORGE_SEAM, return_value=forge):
            outcome = retry_self_review_note.call(self.ticket.pk, PR_URL, 1, "")

        [look] = self.results
        assert look.args == [self.ticket.pk, PR_URL, 2, ""]
        assert f"look 2 of {len(NOTE_LOOK_DELAYS)}" in outcome
        assert not self.ticket.tasks.filter(execution_reason__contains=gate_review_reason(head(2), SLUG)).exists()
        assert forge.notes == []

    def test_the_evidence_of_a_head_a_review_armed_on_the_mr_judged_names_that_reviewer(self) -> None:
        forge = _Forge(head(2))
        seed_merge_safe_verdict(slug=SLUG, pr_id=7, sha=head(2), reviewer="reviewer-task-41")

        with patch(FORGE_SEAM, return_value=forge):
            retry_self_review_note.call(self.ticket.pk, PR_URL, 1, "")

        [evidence] = ReviewEvidence.objects.for_ticket(self.ticket, ReviewEvidence.Kind.COLD_REVIEW).filter(
            head_sha=head(2)
        )
        assert evidence.reviewer_identity == "reviewer-task-41"
        assert [f"sha={head(2)}" in str(note["body"]) for note in forge.notes] == [True]

    def test_the_looks_stop_at_the_bound(self) -> None:
        with (
            patch(FORGE_SEAM, return_value=_Forge(head(2))),
            self.assertLogs("teatree.core.review.self_review_note", level="ERROR") as logged,
        ):
            retry_self_review_note.call(self.ticket.pk, PR_URL, len(NOTE_LOOK_DELAYS), "")

        assert self.results == []
        assert any("no further look" in line for line in logged.output)

    def test_a_pushed_head_that_is_not_live_yet_gets_a_later_look(self) -> None:
        forge = _Forge(head(1))

        with patch(FORGE_SEAM, return_value=forge):
            publish_after_open(self.ticket.pk, pushed_heads={PR_URL: head(2)})

        assert len(forge.notes) == 1
        [look] = self.results
        assert look.args == [self.ticket.pk, PR_URL, 1, head(2)]

    def test_a_ticket_that_owes_no_self_review_queues_nothing(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(role=Ticket.Role.REVIEWER)
        self.ticket.refresh_from_db()

        outcome = publish_self_review_note(self.ticket, PR_URL, host=_Forge(head(2)))

        assert "nothing posted" in outcome
        assert self.results == []
        assert not self.ticket.tasks.filter(status=Task.Status.PENDING).exists()


_NOTE_MODULE = "teatree.core.review.self_review_note"


@contextmanager
def _refused_queue() -> Generator[MagicMock]:
    """The task queue refuses the notes; the in-process post they fall back to is the yielded spy."""
    notes = MagicMock(module_path=f"{_NOTE_MODULE}.publish_self_review_notes")
    notes.enqueue.side_effect = RuntimeError("the task queue is down")
    with (
        patch(f"{_NOTE_MODULE}.publish_self_review_notes", notes),
        patch(f"{_NOTE_MODULE}.job_outstanding", return_value=False),
        patch(f"{_NOTE_MODULE}.publish_after_open") as posting,
    ):
        yield posting


class TestTheNotesPostedInThisProcessWhenTheQueueRefuses:
    """A queue that refuses the notes falls back to posting them here, which a preview records and does not make."""

    def test_a_preview_reports_the_post_and_makes_none(self) -> None:
        attempts: list[EgressAttempt] = []

        with (
            _refused_queue() as posting,
            suppress_on_behalf_egress(lambda *_where: {"ok": True, "ts": "dry-run"}),
            observe_on_behalf_egress(attempts.append),
        ):
            _enqueue_publish(42)

        posting.assert_not_called()
        assert [(attempt.action, attempt.target) for attempt in attempts] == [(SELF_REVIEW_NOTES_WRITE, "ticket 42")]

    def test_outside_a_preview_the_notes_are_posted_in_this_process(self) -> None:
        with _refused_queue() as posting:
            _enqueue_publish(42)

        posting.assert_called_once_with(42)
