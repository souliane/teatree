from unittest.mock import Mock

from teatree.core.models import PullRequest, ReviewVerdict, Task, Ticket
from teatree.core.models.review_target import review_target_for_task


def complete_review_task(task: Task) -> None:
    target = review_target_for_task(task)
    assert target is not None
    ReviewVerdict.objects.create(
        ticket=task.ticket,
        slug=target.slug,
        pr_id=target.pr_id,
        reviewed_sha=target.head_sha,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity="fixture-reviewer",
        blast_class="logic",
        gh_verify_result="green",
    )
    task.complete_with_attempt(result={"review_verdict": {"verdict": "merge_safe"}})


def spend_review_cap(*, slug: str, pr_id: int, pr_url: str, heads: str = "abc") -> Ticket:
    """The author ticket that owns *pr_url*, with one recorded HOLD pass per head digit — the round cap is spent."""
    ticket = Ticket.objects.create(issue_url=f"https://github.com/{slug}/issues/{pr_id}")
    PullRequest.objects.create(ticket=ticket, overlay="teatree", url=pr_url, repo=slug, iid=str(pr_id))
    for digit in heads:
        ReviewVerdict.record(
            pr_id=pr_id,
            slug=slug,
            reviewed_sha=digit * 40,
            verdict="hold",
            reviewer_identity=f"reviewer-agent-{digit}",
            ticket=ticket,
        )
    return ticket


def assert_round_cap_notice(notify: Mock, *, ticket: Ticket, pr_url: str, heads: str = "abc") -> None:
    """The one owner notice names the ticket, the PR and every counted head in full."""
    notify.assert_called_once()
    text = notify.call_args.args[0]
    assert ticket.issue_url in text
    assert pr_url in text
    assert all(digit * 40 in text for digit in heads)
