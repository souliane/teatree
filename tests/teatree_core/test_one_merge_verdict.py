"""One recorded merge_safe verdict at the exact head lets any diff through the merge gate, a guard-rail diff included."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.test import TestCase

from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.models import Finding, ReviewVerdict, ReviewVerdictError
from teatree.core.models.review_verdict import ReviewEvidenceGap
from teatree.core.models.reviewer_lanes import pre_open_reviewer_identity
from teatree.utils.pr_ref import PrRef

SLUG = "example-group/tooling/example-factory"
HEAD = "a" * 40
EARLIER_HEAD = "b" * 40
GUARD_RAIL = ["src/teatree/core/merge/authorization.py", "skills/rules/RULES.md"]
BLOCKING = Finding(severity="major", kind="blocking", summary="the loop never ends", file="src/a.py", line=3)


class _PastTheVerdictGateError(Exception):
    pass


class TestOneVerdictAtTheHeadPassesTheMergeGateForAGuardRailDiff(TestCase):
    def _record(self, identity: str, verdict: str = ReviewVerdict.Verdict.MERGE_SAFE, *, head: str = HEAD) -> None:
        ReviewVerdict.record(
            pr_id=7,
            slug=SLUG,
            reviewed_sha=head,
            verdict=verdict,
            reviewer_identity=identity,
            findings=[BLOCKING] if verdict == ReviewVerdict.Verdict.HOLD else None,
            evidence_gaps=[ReviewEvidenceGap.CI_UNREADABLE] if verdict == ReviewVerdict.Verdict.UNVERIFIED else None,
            conclude_review=False,
        )

    def _merge(self) -> None:
        ref = PrRef(SLUG, 7, "gitlab")
        query = SimpleNamespace(ref=ref, pr_changed_paths=lambda: GUARD_RAIL)
        with (
            patch("teatree.core.merge.execution.assert_merge_provenance_trusted"),
            patch("teatree.core.merge.execution.assert_no_active_review_lock", side_effect=_PastTheVerdictGateError),
        ):
            execute_bound_merge(ref=ref, expected_head_oid=HEAD, query=query)

    def test_one_cold_review_is_enough(self) -> None:
        self._record("cold-reviewer-7")

        with pytest.raises(_PastTheVerdictGateError):
            self._merge()

    def test_the_adopted_pre_open_review_alone_is_enough(self) -> None:
        self._record(pre_open_reviewer_identity(7))

        with pytest.raises(_PastTheVerdictGateError):
            self._merge()

    def test_no_verdict_at_the_head_is_still_refused(self) -> None:
        with pytest.raises(MergePreconditionError, match="no recorded merge_safe ReviewVerdict"):
            self._merge()

    def test_a_verdict_of_a_head_that_has_since_moved_is_refused(self) -> None:
        self._record("cold-reviewer-7", head=EARLIER_HEAD)

        with pytest.raises(MergePreconditionError, match="no recorded merge_safe ReviewVerdict"):
            self._merge()

    def test_a_pre_open_review_of_an_earlier_head_does_not_authorize_the_later_one(self) -> None:
        self._record(pre_open_reviewer_identity(7), head=EARLIER_HEAD)

        with pytest.raises(MergePreconditionError, match="no recorded merge_safe ReviewVerdict"):
            self._merge()

    def test_an_unverified_verdict_at_the_head_is_refused(self) -> None:
        self._record("cold-reviewer-7", ReviewVerdict.Verdict.UNVERIFIED)

        with pytest.raises(MergePreconditionError, match="no recorded merge_safe ReviewVerdict"):
            self._merge()

    def test_a_verdict_store_that_cannot_be_read_stops_the_merge(self) -> None:
        with (
            patch.object(ReviewVerdict.objects, "effective_state_at", side_effect=DatabaseError("unreadable")),
            pytest.raises(DatabaseError),
        ):
            self._merge()

    def test_the_author_of_the_change_cannot_record_the_verdict(self) -> None:
        for author in ("coding-agent", "maker"):
            with pytest.raises(ReviewVerdictError):
                self._record(author)

        with pytest.raises(MergePreconditionError, match="no recorded merge_safe ReviewVerdict"):
            self._merge()

    def test_a_standing_hold_of_another_reviewer_still_refuses_the_pass(self) -> None:
        self._record("cold-reviewer-7")
        self._record(pre_open_reviewer_identity(7), ReviewVerdict.Verdict.HOLD)

        with pytest.raises(MergePreconditionError, match="recorded a HOLD"):
            self._merge()
