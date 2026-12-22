"""A finding judged once in a delivery cycle stays judged: a later head re-opens it only on new evidence."""

import tempfile
from pathlib import Path

from django.test import TestCase

from teatree.core.models import EscalationRequest, Task, Ticket
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_phase_disposition import advance_self_reviewed_ticket
from tests._git_repo import make_git_repo, run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review
from tests.teatree_core.conftest import record_maker_review_for_test

_FILE = "src/teatree/x.py"


def _rated(severity: str, summary: str = "the retry count is not logged", *, kind: str = "") -> dict[str, object]:
    return {"severity": severity, "summary": summary, "kind": kind, "file": _FILE, "line": 3}


class TestAFindingRatedLowOnAnEarlierHead(TestCase):
    def setUp(self) -> None:
        self.repo = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "wt")
        self.first_head = self._commit(_FILE, "total = 1\n")
        self.ticket = author_ticket()
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.repo)})
        completed_self_review(self.ticket, "merge_safe", findings=[_rated("low")], reviewed_sha=self.first_head)

    def _commit(self, name: str, text: str) -> str:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        run_git(self.repo, "add", name)
        run_git(self.repo, "commit", "-q", "-m", f"edit {name}")
        return run_git(self.repo, "rev-parse", "HEAD")

    def _rated_major_at(self, at: str, *extra: dict[str, object]) -> Task:
        return completed_self_review(self.ticket, "hold", findings=[_rated("major"), *extra], reviewed_sha=at)

    def test_is_not_reopened_as_major_when_its_file_did_not_change(self) -> None:
        later = self._rated_major_at(self._commit("src/teatree/other.py", "x = 1\n"))

        review = SelfReview.of_task(later)

        assert review is not None
        assert (review.verdict, review.passed, review.requires_new_head) == ("merge_safe", True, False)
        assert SelfReview.open_hold_for(self.ticket) is None

    def test_starts_no_coding_round_and_raises_no_card(self) -> None:
        later = self._rated_major_at(self._commit("src/teatree/other.py", "x = 1\n"))
        run_git(self.repo, "checkout", "-q", "-b", self.ticket.worktrees.get().branch)
        run_git(self.repo, "branch", "-f", "main", self.first_head)
        record_maker_review_for_test(self.ticket, run_git(self.repo, "rev-parse", "HEAD"))

        advance_self_reviewed_ticket(later, self.ticket)

        assert list(self.ticket.tasks.filter(phase="coding")) == []
        assert not EscalationRequest.objects.exists()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_second_review_of_the_same_head_does_not_reopen_it(self) -> None:
        self._rated_major_at(self.first_head)

        assert SelfReview.open_hold_for(self.ticket) is None

    def test_is_reopened_when_the_diff_changed_the_file_it_cites(self) -> None:
        self._rated_major_at(self._commit(_FILE, "total = 2\n"))

        assert SelfReview.open_hold_for(self.ticket) is not None

    def test_a_new_blocker_beside_it_still_holds(self) -> None:
        other = {**_rated("high", "drops the last row"), "file": "src/teatree/y.py"}
        later = self._rated_major_at(self._commit("src/teatree/other.py", "x = 1\n"), other)

        review = SelfReview.of_task(later)

        assert review is not None
        assert review.requires_new_head
        assert review.settled == frozenset({(_FILE, "the retry count is not logged")})
