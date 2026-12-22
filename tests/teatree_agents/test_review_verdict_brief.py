from unittest.mock import patch

from django.test import TestCase

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.review_verdict_brief import review_verdict_return_lines, reviewed_heads_brief_lines
from teatree.core.models import AutoReviewDispatch, Ticket
from teatree.core.review import comment_checks
from tests.factories import PullRequestFactory, TaskFactory, TicketFactory, WorktreeFactory


def test_the_reviewing_brief_states_the_paragraph_limit_the_comment_check_enforces() -> None:
    with patch.object(comment_checks, "COLLEAGUE_PROSE_CAP_PARAGRAPHS", 7):
        brief = "\n".join(review_verdict_return_lines("", phase="reviewing"))

    assert "at most 7 paragraphs" in brief


class TestReviewRepositoryCoverage(TestCase):
    def test_self_review_covers_declared_repos_with_empty_and_absent_checkout_rows(self) -> None:
        ticket = TicketFactory(repos=["sample/api", "sample/web", "sample/docs", "sample/web"])
        WorktreeFactory(ticket=ticket, repo_path="sample/api", extra={"worktree_path": "/review/api"})
        WorktreeFactory(ticket=ticket, repo_path="sample/web")
        task = TaskFactory(ticket=ticket, phase="reviewing")

        lines = reviewed_heads_brief_lines(task)

        assert "  sample/api: /review/api" in lines
        for repo in ("sample/web", "sample/docs"):
            [row] = [line for line in lines if line.startswith(f"  {repo}:")]
            assert "no recorded checkout" in row
        directions = " ".join(lines)
        assert "diff" in directions
        assert "forge" in directions
        assert "review_venue_limit" in directions

    def test_dispatched_review_explains_how_to_inspect_every_repo_of_the_ticket_its_pr_delivers(self) -> None:
        ticket = TicketFactory(repos=["sample/api", "sample/web"])
        url = "https://gitlab.com/sample/api/-/merge_requests/82"
        PullRequestFactory(ticket=ticket, repo="sample/api", iid="82", url=url)
        reviewer = TicketFactory(role=Ticket.Role.REVIEWER, issue_url=url)
        task = TaskFactory(ticket=reviewer, phase="reviewing")
        WorktreeFactory(ticket=reviewer, repo_path="sample/api", extra={"worktree_path": "/review/dispatched-api"})
        WorktreeFactory(ticket=reviewer, repo_path="elsewhere/web", extra={"worktree_path": "/review/unrelated-web"})
        AutoReviewDispatch.objects.create(slug="sample/api", pr_id=82, head_sha="1" * 40, pr_url=url, task=task)

        lines = phase_specific_lines(task, [])

        assert "  sample/api: /review/dispatched-api" in lines
        assert "  sample/web: no recorded checkout" in lines
        assert all("/review/unrelated-web" not in line for line in lines)
        assert sum("integration_review.repos" in line for line in lines) == 1
