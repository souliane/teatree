import subprocess
from pathlib import Path

import pytest

from teatree.core.models import PlanArtifact, Session, Task, Ticket, Worktree
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_phase_disposition import queue_self_review_rework


def _repo(path: Path, message: str) -> str:
    path.mkdir(parents=True)
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "maker@example.test"],
        ["git", "config", "user.name", "maker"],
        ["git", "commit", "-q", "--allow-empty", "-m", message],
    ):
        subprocess.run(argv, cwd=path, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def _two_repo_ticket(tmp_path: Path) -> tuple[Ticket, str, str]:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        overlay="t3-teatree",
        state=Ticket.State.TESTED,
        issue_url="https://gitlab.com/example-group/example-product/-/work_items/731",
    )
    PlanArtifact.record_bypass(ticket=ticket, plan_text="plan", recorded_by="tests")
    product_head = _repo(tmp_path / "example-product", "product")
    client_head = _repo(tmp_path / "example-client", "client")
    for repo in ("example-product", "example-client"):
        Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path=repo,
            branch="main",
            extra={"worktree_path": str(tmp_path / repo)},
        )
    return ticket, product_head, client_head


def _hold_at(ticket: Ticket, sha: str) -> SelfReview:
    held = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="review"),
        phase="reviewing",
        status=Task.Status.COMPLETED,
    )
    return SelfReview(task_pk=held.pk, verdict="hold", reviewed_sha=sha, findings=())


class TestHoldHeadOfTheReviewedRepo:
    @pytest.mark.django_db
    def test_a_hold_on_the_second_repository_head_goes_back_to_coding(self, tmp_path: Path) -> None:
        ticket, _product_head, client_head = _two_repo_ticket(tmp_path)
        review = _hold_at(ticket, client_head)

        queue_self_review_rework(ticket, review)

        [rework] = Task.objects.filter(ticket=ticket, phase="coding")
        assert rework.parent_task_id == review.task_pk

    @pytest.mark.django_db
    def test_a_hold_whose_commit_no_checkout_holds_keeps_the_rework_on_a_multi_repo_ticket(
        self, tmp_path: Path
    ) -> None:
        ticket, _product_head, _client_head = _two_repo_ticket(tmp_path)
        review = _hold_at(ticket, "f" * 40)

        queue_self_review_rework(ticket, review)

        assert Task.objects.filter(ticket=ticket, phase="coding").count() == 1

    @pytest.mark.django_db
    def test_a_hold_past_its_head_on_the_second_repository_mints_no_rework(self, tmp_path: Path) -> None:
        ticket, _product_head, client_head = _two_repo_ticket(tmp_path)
        review = _hold_at(ticket, client_head)
        subprocess.run(
            ["git", "commit", "-q", "--allow-empty", "-m", "later"], cwd=tmp_path / "example-client", check=True
        )

        queue_self_review_rework(ticket, review)

        assert not Task.objects.filter(ticket=ticket, phase="coding").exists()
