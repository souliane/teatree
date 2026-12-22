"""The cold review's findings, nits included, are fixed before the push; on the open MR no factory nit is posted."""

import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.finding_standard import Finding
from teatree.core.models.repeated_hold import APPROACH_MARKER, queue_rework
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_phase_disposition import advance_coded_ticket, advance_self_reviewed_ticket
from teatree.core.review.nit_lane import WITHHELD, NitPoint
from teatree.core.review.nit_publish import has_nit_receipts, publish_review_nits_with_recovery
from teatree.core.review.self_review_note import publish_self_review_note
from teatree.merge_gates.stray_nits import settle_stray_nits
from tests._git_repo import make_git_repo, run_git
from tests._own_pr_proof import proof_reads
from tests._send_gate import allow_forge_repos
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review, head
from tests.teatree_core.conftest import record_maker_review_for_test
from tests.teatree_core.review.test_nit_lane import _Host

if TYPE_CHECKING:
    from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest

SLUG = "acme/backend"
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/7"
BLOCKER = {"severity": "major", "summary": "the retry never stops", "file": "src/a.py", "line": 4}
NIT_A = {
    "severity": "minor",
    "kind": "nit",
    "summary": "name the helper after its result",
    "file": "src/a.py",
    "line": 3,
}
NIT_B = {"severity": "minor", "kind": "nit", "summary": "group the two imports", "file": "src/c.py", "line": 1}
DESCRIPTION_NIT = {
    "severity": "minor",
    "kind": "nit",
    "subject": "mr_description",
    "summary": "say which tenant the change is for",
    "file": "",
    "line": 0,
}


class _NoteForge:
    """The forge the self-review note is posted on: it records notes and any inline review."""

    def __init__(self, live_head: str) -> None:
        self.live_head = live_head
        self.notes: list[dict[str, object]] = []
        self.review_posts: list[object] = []

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self.live_head

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        return list(self.notes)

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> dict[str, object]:
        self.notes.append({"id": len(self.notes) + 1, "body": body})
        return {"id": len(self.notes)}

    def submit_pr_review(self, **kwargs: object) -> dict[str, object]:
        self.review_posts.append(kwargs)
        return {}


def _completed_rework(ticket: Ticket, review: Task) -> None:
    session = Session.objects.create(ticket=ticket, agent_id="code")
    Task.objects.create(
        ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED, parent_task=review
    )


def _coding_tasks(ticket: Ticket) -> list[Task]:
    return list(Task.objects.filter(ticket=ticket, phase="coding"))


class TestTheColdReviewsNitsAreFixedBeforeThePush(TestCase):
    def setUp(self) -> None:
        self.repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.ticket = author_ticket()
        worktree = WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.repo)})
        run_git(self.repo, "checkout", "-q", "-b", worktree.branch)
        run_git(self.repo, "commit", "-q", "--allow-empty", "-m", "the change under review")
        self.live = run_git(self.repo, "rev-parse", "HEAD")

    def test_two_nits_are_fixed_before_the_first_push_and_no_thread_is_posted(self) -> None:
        review = completed_self_review(self.ticket, "merge_safe", findings=[NIT_A, NIT_B], reviewed_sha=self.live)

        assert advance_self_reviewed_ticket(review, self.ticket) is False
        [rework] = _coding_tasks(self.ticket)
        assert NIT_A["summary"] in rework.execution_reason
        assert NIT_B["summary"] in rework.execution_reason
        assert "change no code" not in rework.execution_reason
        assert "left code nits" in SelfReview.owed_before_open(self.ticket, self.live, queue_review=False)

        Task.objects.filter(pk=rework.pk).update(status=Task.Status.COMPLETED)
        run_git(self.repo, "commit", "-q", "--allow-empty", "-m", "fix both nits")
        fixed = run_git(self.repo, "rev-parse", "HEAD")
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=fixed)
        assert SelfReview.owed_before_open(self.ticket, fixed, queue_review=False) == ""

        forge = _NoteForge(fixed)
        allow_forge_repos(SLUG)
        publish_self_review_note(self.ticket, PR_URL, host=forge)

        [note] = forge.notes
        body = str(note["body"])
        assert NIT_A["summary"] not in body
        assert NIT_B["summary"] not in body
        assert all("finding" not in line.casefold() for line in body.splitlines() if not line.startswith("<!--"))
        assert forge.review_posts == []

    def test_a_blocker_and_a_nit_go_back_together_in_one_rework(self) -> None:
        review = completed_self_review(self.ticket, "hold", findings=[BLOCKER, NIT_A], reviewed_sha=self.live)

        advance_self_reviewed_ticket(review, self.ticket)

        [rework] = _coding_tasks(self.ticket)
        assert BLOCKER["summary"] in rework.execution_reason
        assert NIT_A["summary"] in rework.execution_reason

    def test_a_nit_about_the_description_does_not_hold_the_push(self) -> None:
        record_maker_review_for_test(self.ticket, self.live)
        review = completed_self_review(self.ticket, "merge_safe", findings=[DESCRIPTION_NIT], reviewed_sha=self.live)

        assert advance_self_reviewed_ticket(review, self.ticket) is True
        assert _coding_tasks(self.ticket) == []

    def test_a_nit_round_that_commits_nothing_asks_no_one_and_is_reviewed_again(self) -> None:
        review = completed_self_review(self.ticket, "merge_safe", findings=[NIT_A], reviewed_sha=self.live)
        advance_self_reviewed_ticket(review, self.ticket)
        [rework] = _coding_tasks(self.ticket)
        Task.objects.filter(pk=rework.pk).update(
            status=Task.Status.COMPLETED, created_at=timezone.now() + timedelta(seconds=5)
        )
        rework.refresh_from_db()

        assert advance_coded_ticket(rework, self.ticket) is True
        assert not DeferredQuestion.objects.exists()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED


class TestAfterTheMergeRequestOpensTheFactorysNitsAreNotPosted(TestCase):
    def setUp(self) -> None:
        self.ticket = author_ticket(state=Ticket.State.REVIEW_REQUESTED)

    def test_a_later_reviews_nit_is_not_posted_and_starts_no_push(self) -> None:
        forge = _Host()
        with (
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            proof_reads(own=True, identities={"factory-bot"}),
        ):
            provider.return_value.get_code_host_for_url.return_value = forge
            refusal = publish_review_nits_with_recovery(
                self.ticket, "a" * 40, [Finding.from_dict(NIT_A)], pr_url=PR_URL
            )

        assert refusal == ""
        assert (forge.review_posts, forge.threads, forge.issues, forge.resolved_ids) == ([], [], {}, [])
        point = NitPoint(str(NIT_A["file"]), int(str(NIT_A["line"])), str(NIT_A["summary"]))
        assert has_nit_receipts(self.ticket, PR_URL, "a" * 40, (point,))
        assert _coding_tasks(self.ticket) == []
        merge_request = cast("GitLabMergeRequest", SimpleNamespace(url=PR_URL, discussions=list))
        assert settle_stray_nits(merge_request, forge) is None
        assert _coding_tasks(self.ticket) == []
        self.ticket.refresh_from_db()
        assert [receipt["thread_id"] for receipt in self.ticket.extra["nit_lane_receipts"].values()] == [WITHHELD]

    def test_once_the_change_has_shipped_a_nit_holds_nothing(self) -> None:
        completed_self_review(self.ticket, "merge_safe", findings=[NIT_A], reviewed_sha=head(3))

        review = SelfReview.newest_at(self.ticket, head(3))
        assert review is not None
        assert review.passed


class TestEachNitGetsOneFixRound(TestCase):
    def setUp(self) -> None:
        self.ticket = author_ticket()

    def test_a_nit_named_again_after_its_fix_round_no_longer_holds(self) -> None:
        first = completed_self_review(self.ticket, "merge_safe", findings=[NIT_A], reviewed_sha=head(1))
        _completed_rework(self.ticket, first)

        completed_self_review(self.ticket, "merge_safe", findings=[{**NIT_A, "line": 9}], reviewed_sha=head(2))

        review = SelfReview.newest_at(self.ticket, head(2))
        assert review is not None
        assert review.passed

    @override_settings(MAX_PHASE_ITERATIONS=1)
    def test_new_nits_at_every_lap_stop_holding_once_the_laps_are_spent_and_no_card_is_asked(self) -> None:
        first = completed_self_review(self.ticket, "merge_safe", findings=[NIT_A], reviewed_sha=head(1))
        _completed_rework(self.ticket, first)

        completed_self_review(self.ticket, "merge_safe", findings=[NIT_B], reviewed_sha=head(2))

        review = SelfReview.newest_at(self.ticket, head(2))
        assert review is not None
        assert review.passed
        assert not DeferredQuestion.objects.exists()

    @override_settings(MAX_PHASE_ITERATIONS=1)
    def test_a_nit_only_hold_at_the_blocker_lap_bound_gets_a_plain_rework_and_no_card(self) -> None:
        completed_self_review(self.ticket, "hold", findings=[BLOCKER], reviewed_sha=head(1))
        nit_review = completed_self_review(self.ticket, "merge_safe", findings=[NIT_A], reviewed_sha=head(2))

        review = SelfReview.of_task(nit_review)
        assert review is not None
        queue_rework(self.ticket, review)

        [rework] = [task for task in _coding_tasks(self.ticket) if task.parent_task_id == nit_review.pk]
        assert APPROACH_MARKER not in rework.execution_reason
        assert NIT_A["summary"] in rework.execution_reason
        assert not DeferredQuestion.objects.exists()
