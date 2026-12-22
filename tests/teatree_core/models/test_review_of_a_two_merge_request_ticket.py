"""A ticket delivered as one merge request per repository is reviewed once per merge request, and waits for each."""

import logging
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from django_fsm import can_proceed

from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.review_checkout import MergeRequestReview, pull_request_owing_review
from teatree.core.models.review_target import ReviewTarget, review_target_for_task, verdict_at
from teatree.core.models.self_review import MAX_GATE_REVIEWS_PER_HEAD, ReviewQueueing, queue_review_of
from teatree.utils.git import head_sha
from tests._git_repo import run_git
from tests.factories import planned_ticket
from tests.teatree_core._self_review_helpers import self_review_result
from tests.teatree_core.conftest import record_maker_review_for_test, record_review_context_for_test
from tests.teatree_core.models._shared import _init_repo_with_branch

_PRODUCT = "example-group/example-product"
_SERVICE = "example-group/platform/example-service"
_MERGE_REQUESTS = {
    _PRODUCT: ("https://gitlab.com/example-group/example-product/-/merge_requests/101", 101),
    _SERVICE: ("https://gitlab.com/example-group/platform/example-service/-/merge_requests/202", 202),
}


def _ticket(tmp_path: Path, slugs: tuple[str, ...]) -> tuple[Ticket, dict[str, str]]:
    ticket = planned_ticket(
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.TESTED,
        issue_url="https://gitlab.com/example-group/example-product/-/issues/1",
        repos=list(slugs),
    )
    heads: dict[str, str] = {}
    for index, slug in enumerate(slugs):
        checkout = tmp_path / slug.rpartition("/")[2]
        _init_repo_with_branch(checkout, branch="feature", commits_ahead=index + 1)
        run_git(checkout, "remote", "add", "origin", f"https://gitlab.com/{slug}.git")
        run_git(checkout, "update-ref", "refs/remotes/origin/main", "main")
        Worktree.objects.create(
            ticket=ticket, repo_path=slug.rpartition("/")[2], branch="feature", extra={"worktree_path": str(checkout)}
        )
        url, iid = _MERGE_REQUESTS[slug]
        PullRequest.objects.create(
            ticket=ticket, overlay=ticket.overlay, url=url, repo=slug, iid=str(iid), state=PullRequest.State.OPEN
        )
        heads[slug] = head_sha(str(checkout))
    record_review_context_for_test(ticket)
    record_maker_review_for_test(ticket, heads[slugs[0]])
    return ticket, heads


@contextmanager
def _forge_heads(heads: dict[str, str]) -> Generator[None]:
    def live(*, slug: str, pr_id: int, host_kind: str = "gitlab") -> LiveHeadRead:
        return LiveHeadRead.of(heads[slug])

    with (
        patch("teatree.core.review.verdict_head_binding.live_head_at", side_effect=live),
        patch("teatree.agents.review_envelope_recorder.live_head_at", side_effect=live),
        patch("teatree.core.review.live_head.live_head_at", side_effect=live),
    ):
        yield


def _pending_review(ticket: Ticket) -> Task:
    return ticket.tasks.get(phase="reviewing", status=Task.Status.PENDING)


def _review_merge_safe(task: Task, heads: dict[str, str], slug: str) -> None:
    result = self_review_result("merge_safe", reviewed_sha=heads[slug], reviewed_heads=heads)
    result["integration_review"] = {"repos": list(heads)}
    task.claim(claimed_by="review")
    with _forge_heads(heads):
        assert record_returned_review_envelope(task, result, phase="reviewing") == ""
        task.complete_with_attempt(result=result)


def _reviewing_task(ticket: Ticket, *, status: str, reason: str) -> Task:
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket),
        phase="reviewing",
        status=status,
        execution_reason=reason,
    )


def _bound_to(task: Task) -> tuple[str, int]:
    target = review_target_for_task(task)
    assert target is not None, task.execution_reason
    return target.slug, target.pr_id


@pytest.mark.django_db
class TestATwoMergeRequestTicket:
    def test_each_review_is_bound_to_one_merge_request_and_the_ticket_waits_for_both(self, tmp_path: Path) -> None:
        ticket, heads = _ticket(tmp_path, (_PRODUCT, _SERVICE))

        first = ticket.schedule_review()
        assert _bound_to(first) == (_PRODUCT, 101)

        _review_merge_safe(first, heads, _PRODUCT)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert not can_proceed(ticket.review)

        second = _pending_review(ticket)
        assert _bound_to(second) == (_SERVICE, 202)
        service_target = review_target_for_task(second)
        assert service_target is not None
        assert verdict_at(replace(service_target, head_sha=heads[_SERVICE])) is None
        assert verdict_at(replace(service_target, head_sha=heads[_PRODUCT])) is None

        _review_merge_safe(second, heads, _SERVICE)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        for slug, (_url, iid) in _MERGE_REQUESTS.items():
            recorded = verdict_at(ReviewTarget(slug=slug, pr_id=iid, head_sha=heads[slug], claim_head_sha=heads[slug]))
            assert recorded is not None
            assert recorded.is_merge_safe()

    def test_a_new_review_takes_the_merge_request_whose_head_moved_and_none_is_left_unbound(
        self, tmp_path: Path
    ) -> None:
        ticket, heads = _ticket(tmp_path, (_PRODUCT, _SERVICE))
        _review_merge_safe(ticket.schedule_review(), heads, _PRODUCT)
        _review_merge_safe(_pending_review(ticket), heads, _SERVICE)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.TESTED)
        ticket.refresh_from_db()

        both_reviewed = ticket.schedule_review()
        assert _bound_to(both_reviewed) == (_PRODUCT, 101)
        Task.objects.filter(pk=both_reviewed.pk).update(status=Task.Status.FAILED)

        run_git(tmp_path / "example-service", "commit", "--allow-empty", "-m", "rework the service side")
        assert _bound_to(ticket.schedule_review()) == (_SERVICE, 202)

    @pytest.mark.parametrize("case", ["queued", "capped", "shipping_hold"])
    def test_a_merge_request_whose_head_cannot_be_read_stays_owed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str
    ) -> None:
        ticket, heads = _ticket(tmp_path, (_PRODUCT, _SERVICE))
        shutil.rmtree(tmp_path / "example-service")
        unread = MergeRequestReview(head="", repo=_SERVICE)
        first = ticket.schedule_review()
        assert _bound_to(first) == (_PRODUCT, 101)
        if case == "capped":
            for _ in range(MAX_GATE_REVIEWS_PER_HEAD):
                _reviewing_task(ticket, status=Task.Status.FAILED, reason=unread.reason)
        if case == "shipping_hold":
            Ticket.objects.filter(pk=ticket.pk).update(extra={**ticket.extra, "shipping_hold": {"reason": "held"}})

        with caplog.at_level(logging.INFO, logger="teatree.core.models.task_phase_disposition"):
            _review_merge_safe(first, heads, _PRODUCT)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert pull_request_owing_review(ticket) == unread
        queued = ticket.tasks.filter(
            phase="reviewing", status=Task.Status.PENDING, execution_reason__startswith=unread.reason
        )
        assert queued.count() == (0 if case == "capped" else 1)
        [logged] = [record for record in caplog.records if "Code review owed" in record.getMessage()]
        assert logged.levelno == (logging.WARNING if case == "capped" else logging.INFO)

    def test_asking_again_reuses_the_review_already_in_flight_and_stays_routine(self, tmp_path: Path) -> None:
        ticket, _heads = _ticket(tmp_path, (_PRODUCT, _SERVICE))

        first = queue_review_of(ticket, "", _SERVICE)
        second = queue_review_of(ticket, "", _SERVICE)

        assert (first.outcome, second.outcome) == (ReviewQueueing.QUEUED, ReviewQueueing.REUSED)
        assert first.message == second.message
        assert first.log_level == second.log_level == logging.INFO
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).count() == 1


@pytest.mark.django_db
class TestAOneMergeRequestTicket:
    def test_it_advances_on_its_one_review(self, tmp_path: Path) -> None:
        ticket, heads = _ticket(tmp_path, (_SERVICE,))

        review = ticket.schedule_review()
        assert _bound_to(review) == (_SERVICE, 202)
        _review_merge_safe(review, heads, _SERVICE)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
