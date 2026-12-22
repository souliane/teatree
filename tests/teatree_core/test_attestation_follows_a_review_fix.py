"""A review fix that moves the merge request head is attested on the new head with no person involved."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.core.factory.task_relevance import state_irrelevance_reason
from teatree.core.gates.anti_vacuity_gate import recorded_attestation
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.review_checkout import gate_review_reason
from teatree.utils.pr_ref import PrRef
from tests._merges_without_e2e import merging_without_e2e
from tests._stranded_fixtures import Slot, held
from tests.factories import waive_rubric

_SLUG = "example-group/example-product"
_MR = 77
_ATTESTED_BEFORE_THE_FIX = "1" * 40


def _merge_request_moved_by_a_fix(tmp_path: Path, number: int) -> tuple[Ticket, str]:
    slot = Slot.build(tmp_path)
    ticket = held(slot, number, Ticket.State.PR_OPENED)
    waive_rubric(ticket)
    PullRequest.objects.create(
        ticket=ticket,
        overlay=ticket.overlay,
        url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{_MR}",
        repo=_SLUG,
        iid=str(_MR),
    )
    ticket.record_anti_vacuity_attestation(_ATTESTED_BEFORE_THE_FIX, "mapped", ["tests/test_fix.py::test_fix"])
    return ticket, slot.local_head


def _merge(head: str) -> None:
    assert_ticket_scoped_gates(PrRef(_SLUG, _MR), head_sha=head)


def _own_review(head: str) -> dict[str, object]:
    return {
        "summary": "Own review of the ticket branch at the head the review fix produced.",
        "review_verdict": {"verdict": "merge_safe", "reviewed_sha": head, "findings": []},
        "review_context": {
            "work_item": "https://gitlab.com/example-group/example-product/-/work_items/21",
            "documents": ["https://example.test/specification/21"],
            "analysis": "Compared the branch diff with every acceptance criterion of the issue.",
        },
        "anti_vacuity": {
            "ac_coverage": "Every acceptance criterion maps to a test in the branch.",
            "proven_tests": ["tests/test_fix.py::test_fix"],
            "no_new_tests": False,
        },
    }


class TestAttestationFollowsAReviewFix:
    @pytest.fixture(autouse=True)
    def _merging_without_e2e(self) -> Iterator[None]:
        with merging_without_e2e():
            yield

    @pytest.mark.django_db
    def test_a_merge_refused_on_a_stale_attestation_queues_one_own_review_that_attests_the_new_head(
        self,
        tmp_path: Path,
    ) -> None:
        ticket, head = _merge_request_moved_by_a_fix(tmp_path, 21)

        for _ in range(2):
            with pytest.raises(MergePreconditionError, match="stale"):
                _merge(head)

        [review] = ticket.tasks.filter(phase="reviewing")
        assert review.execution_reason == gate_review_reason(head, _SLUG)
        assert state_irrelevance_reason(review) is None
        review.claim(claimed_by="loop-slot")
        with patch.object(CodeHostQuery, "live_head_read", return_value=LiveHeadRead(sha=head, unreadable=False)):
            attempt = record_result_envelope(
                review, _own_review(head), phase="reviewing", usage=AttemptUsage(tool_calls=3)
            )

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert recorded_attestation(ticket, head)["head_sha"] == head
        _merge(head)

    @pytest.mark.django_db
    def test_control_an_open_task_on_the_ticket_gets_no_second_one_from_the_refusal(self, tmp_path: Path) -> None:
        ticket, head = _merge_request_moved_by_a_fix(tmp_path, 1502)
        Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="debugging")

        with pytest.raises(MergePreconditionError, match="stale"):
            _merge(head)

        assert not ticket.tasks.filter(phase="reviewing").exists()
