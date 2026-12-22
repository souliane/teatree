import subprocess
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.self_review import SelfReview
from teatree.smoke import smoke_rubric

REPO = "example-factory"


def _git(checkout: Path, *argv: str) -> str:
    return subprocess.run(["git", *argv], cwd=checkout, check=True, capture_output=True, text=True).stdout.strip()


def _commit(checkout: Path, name: str, text: str) -> str:
    target = checkout / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(checkout, "add", name)
    _git(checkout, "commit", "-q", "-m", f"edit {name}")
    return _git(checkout, "rev-parse", "HEAD")


def _smoke_ticket_reviewed_at_its_head(checkout: Path) -> tuple[Ticket, str]:
    checkout.mkdir()
    _git(checkout, "init", "-q", "-b", "831-smoke")
    _git(checkout, "config", "user.email", "maker@example.test")
    _git(checkout, "config", "user.name", "maker")
    reviewed = _commit(checkout, smoke_rubric.PATH, "- Run: smoke-1\n")
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        overlay="t3-teatree",
        state=Ticket.State.SELF_REVIEWED,
        issue_url="https://gitlab.com/example-group/tooling/example-factory/-/issues/831",
    )
    Worktree.objects.create(
        ticket=ticket, overlay="t3-teatree", repo_path=REPO, branch="831-smoke", extra={"worktree_path": str(checkout)}
    )
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="review"),
        phase="reviewing",
        status=Task.Status.COMPLETED,
    )
    verdict = {"verdict": "merge_safe", "reviewed_sha": reviewed, "findings": []}
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), result={"review_verdict": verdict})
    return ticket, reviewed


class TestSmokeRubricCommitKeepsTheSelfReview:
    @pytest.mark.django_db
    def test_a_reviewer_committing_its_rubric_row_keeps_the_self_review_of_the_smoke_branch(
        self, tmp_path: Path
    ) -> None:
        checkout = tmp_path / REPO
        ticket, reviewed = _smoke_ticket_reviewed_at_its_head(checkout)
        head = _commit(checkout, smoke_rubric.PATH, "- Run: smoke-1\n| self-review | review | worked |\n")

        review = SelfReview.newest_at(ticket, head, repo=REPO)

        assert review is not None
        assert review.reviewed_sha == reviewed

    @pytest.mark.django_db
    def test_a_code_commit_on_the_smoke_branch_still_owes_a_new_self_review(self, tmp_path: Path) -> None:
        checkout = tmp_path / REPO
        ticket, _reviewed = _smoke_ticket_reviewed_at_its_head(checkout)
        head = _commit(checkout, "src/teatree/smoke/smoke_ticket.py", "changed\n")

        assert SelfReview.newest_at(ticket, head, repo=REPO) is None
