"""A standing substrate grant changes who authorizes a substrate merge, never what the merge must prove.

The standing grant lifted the substrate hold on a PR whose body disclosed "not independently re-verified here" while
rubric rows were failing. Both halves are refused at the keystone with the grant on: a row of the PR's own ticket that
is not PASS at the live head, and a body that discloses an unverified or incomplete state.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import PrMessage
from teatree.core.merge import MergePreconditionError, merge_ticket_pr
from teatree.core.models import MergeClear, PullRequest, Rubric, Ticket
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests._substrate_grant import record_substrate_auto_merge_grant
from tests.teatree_core.conftest import record_merge_prerequisites_for_test, seed_merge_safe_verdict

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_SHA = "a" * 40
_GRADER = "cold-reviewer"
_CITATION = "unit: tests/teatree_core/test_merge_standing_grant_integrity.py"
_PR_MESSAGE = "teatree.core.merge.ci_rollup.CodeHostQuery.pr_message"


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _substrate_ticket(*, grades: tuple[str, ...]) -> MergeClear:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
    record_substrate_auto_merge_grant(ticket.overlay, "owner:standing")
    record_merge_prerequisites_for_test(ticket, _SHA)
    PullRequest.objects.create(
        ticket=ticket,
        overlay=ticket.overlay,
        url="https://gitlab.com/souliane/teatree/-/merge_requests/5939",
        repo="souliane/teatree",
        iid="5939",
    )
    rubric = Rubric.populate(ticket, [f"AC{index} holds" for index in range(len(grades))])
    for criterion, status in zip(rubric.criteria.all(), grades, strict=True):
        criterion.record_grade(status=status, grader_identity=_GRADER, reviewed_sha=_SHA, rationale=_CITATION)
    return MergeClear.objects.create(
        ticket=ticket,
        pr_id=5939,
        slug="souliane/teatree",
        reviewed_sha=_SHA,
        reviewer_identity=_GRADER,
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.SUBSTRATE,
        host_kind="gitlab",
    )


def _merge(clear: MergeClear, *, body: str = "## What\nA change.\n\n## Why\nBecause.") -> object:
    seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
    with (
        patch(_PR_MESSAGE, return_value=PrMessage("feat(coordinator): carry the coordinator", body)),
        patch_gitlab(GitLabApiStub(sha=_SHA)),
    ):
        return merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")


class TestStandingGrantStillProvesTheMerge(TestCase):
    def test_a_failing_rubric_row_is_refused_with_the_grant_on(self) -> None:
        clear = _substrate_ticket(grades=("pass", "fail"))

        with pytest.raises(MergePreconditionError, match="AC1 holds"):
            _merge(clear)

        clear.ticket.refresh_from_db()
        assert clear.ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_a_pr_whose_rows_all_pass_and_whose_body_discloses_nothing_merges(self) -> None:
        clear = _substrate_ticket(grades=("pass", "pass"))

        _merge(clear)

        clear.ticket.refresh_from_db()
        assert clear.ticket.state == Ticket.State.MERGED

    def test_a_disclosure_in_the_body_is_refused_even_when_every_row_passes(self) -> None:
        clear = _substrate_ticket(grades=("pass", "pass"))

        with pytest.raises(MergePreconditionError, match="discloses an unverified or incomplete state"):
            _merge(clear, body="Carries the coordinator code; not independently re-verified here.")

        clear.ticket.refresh_from_db()
        assert clear.ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_an_unchecked_acceptance_box_carried_from_a_member_pr_is_refused(self) -> None:
        clear = _substrate_ticket(grades=("pass",))

        with pytest.raises(MergePreconditionError, match="unchecked-box"):
            _merge(clear, body="## Acceptance\n- [ ] the worker restarts cleanly")
