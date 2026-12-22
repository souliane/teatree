# test-path: cross-cutting — the bound merge, the review-note gate, the note's writer and the GitHub client together.
"""The factory merges its own GitHub pull request only at a head its published code review note passed."""

import json
from unittest.mock import patch

import pytest
from django.utils.module_loading import import_string
from django_tasks_db.models import DBTaskResult

from teatree.backends.github import GitHubCodeHost
from teatree.core.gates.review_note_gate import assert_review_note_published
from teatree.core.merge.errors import MergeAwaitingNoteError
from teatree.core.models import PullRequest, ReviewEvidence, Ticket
from teatree.core.review.owed_note import publish_owed_note
from teatree.core.review.self_review_note import MARKER_PREFIX
from teatree.loop.scanners.pr_sweep_github import GitHubPrApiClient
from tests._github_api_fake import TOKEN
from tests.teatree_core.conftest import seed_merge_safe_verdict
from tests.teatree_forge_writes.test_personal_merge_rule_github import (
    HEAD,
    ISSUE_URL,
    MERGED,
    OWNER_ON_GITHUB,
    PR_ID,
    PR_URL,
    SLUG,
    _PersonalGitHubInstance,
)

_COMMENTS = f"/repos/{SLUG}/issues/{PR_ID}/comments"
_NOTE_GATE = "teatree.core.gates.review_note_gate.assert_review_note_published"


def note(
    head: str = HEAD, verdict: str = "merge_safe", *, by: str = OWNER_ON_GITHUB, note_id: object = 901
) -> dict[str, object]:
    body = f"{MARKER_PREFIX} sha={head} verdict={verdict} -->\n**Code review: {verdict}**"
    return {"id": note_id, "user": {"login": by}, "body": body}


class _OrderedPullRequest(_PersonalGitHubInstance):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch(_NOTE_GATE, assert_review_note_published))
        self.enterContext(
            patch(
                "teatree.core.forge_host_factory.ladder_github_host",
                side_effect=lambda _url, _action: GitHubCodeHost(token=TOKEN),
            )
        )
        self.notes: list[dict[str, object]] = []
        self.order()
        seed_merge_safe_verdict(slug=SLUG, pr_id=PR_ID, sha=HEAD)

    def _serve(self) -> None:
        super()._serve()
        self.github.answer("GET", f"{_COMMENTS}?per_page=100", self.notes)
        self.github.answer("POST", _COMMENTS, {"id": 950}, status=201)

    def waits(self, *, saying: str) -> None:
        with pytest.raises(MergeAwaitingNoteError, match=f"waits for its code review note: {saying}"):
            self.merge()
        assert self.merge_sent() == []

    def posted(self) -> list[str]:
        return [
            json.loads(request.content)["body"]
            for request in self.github.requests
            if (request.method, request.url.path) == ("POST", _COMMENTS)
        ]

    @staticmethod
    def queued() -> list[DBTaskResult]:
        return list(DBTaskResult.objects.filter(task_path=publish_owed_note.module_path))

    def the_queued_note_lands(self) -> None:
        [job] = self.queued()
        import_string(job.task_path).call(*job.args_kwargs["args"])
        [body] = self.posted()
        self.notes.append({"id": 950, "user": {"login": OWNER_ON_GITHUB}, "body": body})


class TestOurPullRequestWaitsForItsPublishedReviewNote(_OrderedPullRequest):
    def test_a_passed_head_with_no_note_gets_it_queued_once_and_merges_once_it_lands(self) -> None:
        for _ in range(2):
            self.waits(saying=f"no published code review note names the head {HEAD[:12]}; .* is queued")

        self.the_queued_note_lands()

        assert f"sha={HEAD} verdict=merge_safe -->" in self.posted()[0]
        assert self.merge() == MERGED
        assert len(self.posted()) == 1

    def test_on_a_tickets_pull_request_the_owed_note_records_the_review_evidence(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=ISSUE_URL, state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, url=PR_URL, repo=SLUG, iid=str(PR_ID))
        self.waits(saying="no published code review note")

        self.the_queued_note_lands()

        [evidence] = ReviewEvidence.objects.for_ticket(ticket, ReviewEvidence.Kind.COLD_REVIEW)
        assert (evidence.head_sha, evidence.verdict) == (HEAD, "merge_safe")

    def test_it_waits_before_anyones_approval_is_read(self) -> None:
        self.waits(saying="no published code review note")

        assert not [target for target in self.github.targets if "/reviews" in target]

    def test_a_note_that_does_not_pass_the_live_head_is_not_enough(self) -> None:
        cases = {
            "an earlier head": (note("c" * 40), "no published"),
            "a held head": (note(verdict="hold"), f"the code review note at {HEAD[:12]} says hold, not merge_safe"),
            "a replaced note": (note(verdict="superseded"), ".* says superseded, not merge_safe"),
            "a colleague's copy": (note(by="a-colleague"), "no published"),
            "an unpublished note": (note(note_id=None), "no published"),
        }
        for case, (posted, refusal) in cases.items():
            with self.subTest(case=case):
                self.notes = [posted]
                self.waits(saying=refusal)

    def test_notes_that_break_off_on_a_later_page_are_unread_never_read_short(self) -> None:
        self.notes = [note()]
        serve = super()._serve

        def broken_off() -> None:
            serve()
            later = f"https://api.github.com{_COMMENTS}?per_page=100&page=2"
            first = f"{_COMMENTS}?per_page=100"
            self.github.answer("GET", first, self.notes, headers={"link": f'<{later}>; rel="next"'})
            self.github.answer("GET", f"{first}&page=2", {"message": "try again"})

        with patch.object(self, "_serve", broken_off):
            self.waits(saying="its notes could not be read")
        assert self.queued() == []

    def test_the_sweep_reads_it_as_a_wait_not_a_refusal(self) -> None:
        self._serve()

        result = GitHubPrApiClient().merge_pr_bound(slug=SLUG, pr_id=PR_ID, expected_head_oid=HEAD)

        assert (result.merged, result.waiting) == (False, True), result.refusal
        assert "waits for its code review note" in result.refusal


class TestWhosePullRequestItIs(_OrderedPullRequest):
    def test_someone_elses_is_left_to_the_owners_order_and_gets_no_note(self) -> None:
        self.author = "a-colleague"

        assert self.merge() == MERGED
        assert self.queued() == []

    def test_one_the_github_app_opened_for_our_ticket_is_ours(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=ISSUE_URL, state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, url=PR_URL, repo=SLUG, iid=str(PR_ID))
        self.author = "example-factory-app[bot]"

        self.waits(saying="no published code review note")

    def test_one_whose_author_github_does_not_name_waits(self) -> None:
        self.author = ""

        self.waits(saying="its author could not be read")
        assert self.queued() == []

    def test_one_waits_while_our_own_login_cannot_be_read(self) -> None:
        self.notes = [note()]
        serve = super()._serve

        def with_no_login() -> None:
            serve()
            self.github.answer("GET", "/user", {"message": "Bad credentials"}, status=401)

        with patch.object(self, "_serve", with_no_login):
            self.waits(saying="our own login could not be read")
        assert self.queued() == []
