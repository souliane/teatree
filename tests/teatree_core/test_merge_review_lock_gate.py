"""The #1405 merge-decision-point consult: refuse a merge while a review is in flight.

``execute_bound_merge`` is the single chokepoint both autonomous merge paths
(the keystone CLEAR path and the solo-overlay bypass) converge on before the
forge squash PUT — the same chokepoint ``assert_review_verdict_gate``
runs at. This adds a second, independent consult: even when a recorded
``merge_safe`` verdict exists at the live head, a merge is refused while the
per-MR :class:`~teatree.core.models.mr_review_lock.MRReviewLock` is actively
held (``review_dispatched``, not yet stale) — a
concurrently-dispatched review could still be about to record a HOLD.

Drives the REAL ``merge_ticket_pr`` -> ``execute_bound_merge`` chokepoint (only
the GitLab HTTP client is stubbed), so the refusal test is the RED-before-fix
anti-vacuity proof: on pre-#1405 code (no lock consult) this scenario merges.
"""

import pytest
from django.test import TestCase

from teatree.core.merge import MergeOutcome, MergePreconditionError, merge_ticket_pr
from teatree.core.models import MergeAudit, MergeClear, MRReviewLock, ReviewVerdict, Ticket
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.factories import waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_SLUG = "souliane/teatree"
_PR = 1405
_HEAD = "c" * 40


def _clear(*, ticket: Ticket | None = None) -> MergeClear:
    # The rubric done-gate runs at this chokepoint; the real path has an independent
    # verifier grade the rubric, so the audited bypass stands in (cf. _seed_sibling_verdict).
    if ticket is not None:
        waive_rubric(ticket)
        record_merge_prerequisites_for_test(ticket, _HEAD)
    return MergeClear.objects.create(
        ticket=ticket,
        pr_id=_PR,
        slug=_SLUG,
        reviewed_sha=_HEAD,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.DOCS,
        host_kind="gitlab",
    )


def _seed_merge_safe_verdict() -> None:
    ReviewVerdict.record(
        pr_id=_PR,
        slug=_SLUG,
        reviewed_sha=_HEAD,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity="cold-reviewer",
    )


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _merge(clear: MergeClear) -> MergeOutcome:
    with patch_gitlab(GitLabApiStub(sha=_HEAD)):
        return merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")


class TestMergeRefusedWhileReviewLockHeld(TestCase):
    def test_refused_while_lock_is_review_dispatched(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket=ticket)
        _seed_merge_safe_verdict()
        lock = MRReviewLock.acquire(slug=_SLUG, pr_id=_PR, holder="t3:reviewer-agent-b")
        assert lock is not None

        with pytest.raises(MergePreconditionError, match="review_dispatched") as excinfo:
            _merge(clear)

        assert "t3:reviewer-agent-b" in str(excinfo.value)
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None
        assert not MergeAudit.objects.filter(clear=clear).exists()


class TestMergeProceedsWhenLockIsNotHeld(TestCase):
    def test_proceeds_with_no_lock_row_at_all(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket=ticket)
        _seed_merge_safe_verdict()
        assert MRReviewLock.objects.count() == 0

        outcome = _merge(clear)

        ticket.refresh_from_db()
        assert outcome.merged_sha
        assert ticket.state == Ticket.State.MERGED

    def test_proceeds_once_the_lock_has_resolved(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket=ticket)
        _seed_merge_safe_verdict()
        MRReviewLock.acquire(slug=_SLUG, pr_id=_PR, holder="t3:reviewer-agent-b")
        MRReviewLock.resolve(slug=_SLUG, pr_id=_PR, holder="t3:reviewer-agent-b")

        outcome = _merge(clear)

        ticket.refresh_from_db()
        assert outcome.merged_sha
        assert ticket.state == Ticket.State.MERGED

    def test_expired_unresolved_lock_escalates_then_proceeds(self) -> None:
        # Low finding: an expired-but-unresolved dispatch lock (a slow/crashed
        # reviewer that never recorded a verdict) is NOT silently treated as
        # "no review in flight" — the first attempt refuses (escalation) and
        # reconciles; a subsequent attempt proceeds (bounded, never a lockout).
        import datetime as dt

        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = _clear(ticket=ticket)
        _seed_merge_safe_verdict()
        MRReviewLock.acquire(slug=_SLUG, pr_id=_PR, holder="t3:reviewer-agent-b", ttl=dt.timedelta(seconds=-1))

        with pytest.raises(MergePreconditionError, match="expired without recording a verdict"):
            _merge(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        # The escalation reconciled the stale row → the next attempt proceeds.
        assert MRReviewLock.expired_unresolved_lock_for(slug=_SLUG, pr_id=_PR) is None

        outcome = _merge(clear)
        ticket.refresh_from_db()
        assert outcome.merged_sha
        assert ticket.state == Ticket.State.MERGED
