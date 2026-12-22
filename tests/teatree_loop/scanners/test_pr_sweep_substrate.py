"""The solo-overlay sweep honours the standing substrate authorization.

The keystone/CLEAR path reads the owner's standing substrate-merge grant before it
holds a substrate merge. The solo-overlay sweep path held every substrate PR
unconditionally, so the same PR under the same grant was merged by one path and
blocked by the other.

These tests pin the fix from both ends: the sweep merges when the grant is
recorded, still holds when none is, and — the regression a single-path test
would have missed — the sweep and the keystone reach the SAME authorization
decision for the same PR under the same grant. The safety floor is asserted
explicitly: with no independent cold-review verdict at the live head, no standing
authorization merges a substrate PR through either path.
"""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from teatree.core.merge import MergePreconditionError, assert_merge_preconditions
from teatree.core.merge.substrate_standing import resolve_overlay_by_repo_identity, substrate_standing_authorization
from teatree.core.models import DeferredQuestion, MergeClear, OperatorIdentity, ReviewVerdict, Ticket
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier
from teatree.loop.scanners.pr_sweep_substrate import solo_overlay_substrate_authorized
from teatree.loop.scanners.pr_sweep_types import BoundMergeResult
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declare, entry
from tests._dispatched_verdicts import dispatched_review_task
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests._pr_ledger import own_pr
from tests._substrate_grant import record_substrate_auto_merge_grant
from tests.factories import waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


SLUG = "souliane/teatree"
OVERLAY = "t3-teatree"
HEAD = "c" * 40
MERGED_SHA = "abcdef1234567890abcdef1234567890abcdef12"
PR_ID = 3648
OWNER = "slack:U0STANDING"
SUBSTRATE_PATH = "src/teatree/core/merge/authorization.py"


@pytest.fixture(autouse=True)
def _the_grants_owner_is_an_admin() -> None:
    owner = get_user_model().objects.create_superuser("standing-owner", email="", password=None)
    OperatorIdentity.objects.create(user=owner, platform="slack", handle=OWNER.removeprefix("slack:"))


@pytest.fixture(autouse=True)
def _the_repository_allows_unattended_merges(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("teatree", SLUG)])


@pytest.fixture(autouse=True)
def _gitlab_forge() -> Iterator[None]:
    with patch_gitlab(GitLabApiStub(sha=HEAD, changed_paths=(SUBSTRATE_PATH,))):
        yield


@pytest.fixture(autouse=True)
def _repo_internal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.review.head_provenance.repo_is_internal", lambda *a, **k: True)
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


@contextmanager
def _teatree_owns_slug() -> Generator[None]:
    """Pin ``SLUG`` to the bundled overlay so repo-identity resolution is deterministic."""
    from teatree.core.overlay_loader import get_all_overlays

    overlay = get_all_overlays()[OVERLAY]
    with patch.object(type(overlay), "get_workspace_repos", return_value=[SLUG]):
        yield


@contextmanager
def _standing_grant() -> Generator[None]:
    grant = record_substrate_auto_merge_grant(OVERLAY, OWNER)
    try:
        yield
    finally:
        grant.delete()


@dataclass(slots=True)
class _FakeApi:
    """``PrApiClient`` stand-in — the forge is the only unstoppable external here."""

    prs: list[PrSummary]
    merge_pr_calls: list[tuple[str, int, str]] = field(default_factory=list)

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        return [pr for pr in self.prs if pr.slug == slug]

    def merge_pr_bound(self, *, slug: str, pr_id: int, expected_head_oid: str) -> BoundMergeResult:
        self.merge_pr_calls.append((slug, pr_id, expected_head_oid))
        return BoundMergeResult(merged=True, merged_sha=MERGED_SHA)


@dataclass(slots=True)
class _FakeKeystone:
    """``MergeKeystone`` stand-in — the solo path never reaches it (no CLEAR row)."""

    calls: list[int] = field(default_factory=list)

    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        self.calls.append(clear_id)
        return True, MERGED_SHA, "", "", ""


@dataclass(slots=True)
class _FakePinger:
    calls: list[tuple[str, str]] = field(default_factory=list)

    def ping(self, *, text: str, idempotency_key: str) -> None:
        self.calls.append((text, idempotency_key))


def _open_pr() -> PrSummary:
    own_pr(SLUG, PR_ID)
    return PrSummary(
        slug=SLUG,
        number=PR_ID,
        head_sha=HEAD,
        is_draft=False,
        has_changes_requested=False,
        url=f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}",
        title="substrate change",
        author="souliane",
        same_repo=True,
    )


def _record_cold_review() -> ReviewVerdict:
    return ReviewVerdict.record(
        pr_id=PR_ID,
        slug=SLUG,
        reviewed_sha=HEAD,
        verdict="merge_safe",
        reviewer_identity="cold-reviewer",
        task=dispatched_review_task(slug=SLUG, pr_id=PR_ID, sha=HEAD),
    )


def _substrate_clear() -> MergeClear:
    ticket = Ticket.objects.create(
        overlay=OVERLAY,
        issue_url=f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}",
        state=Ticket.State.REVIEW_REQUESTED,
    )
    waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
    record_merge_prerequisites_for_test(ticket, HEAD)
    return MergeClear.objects.create(
        ticket=ticket,
        pr_id=PR_ID,
        slug=SLUG,
        reviewed_sha=HEAD,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.SUBSTRATE,
    )


def _sweep_merges(*, standing_authorizer: str = "") -> bool:
    """Run the solo-overlay sweep over one substrate PR; True iff it merged."""
    api = _FakeApi(prs=[_open_pr()])
    scanner = PrSweepScanner(
        repos=(SLUG,),
        api=api,
        keystone=_FakeKeystone(),
        notifier=NullMergeNotifier(),
        overlay=OVERLAY,
        solo_overlay=True,
        self_identities=("souliane",),
        substrate_pinger=_FakePinger(),
        substrate_standing_authorizer=standing_authorizer,
    )
    signals = scanner.scan()
    merged = [signal for signal in signals if signal.payload["merged"]]
    return bool(api.merge_pr_calls) and bool(merged)


def _keystone_refusal(*, human_authorized: str) -> str:
    """The keystone's refusal message for the equivalent substrate CLEAR, or ``""``."""
    clear = _substrate_clear()
    _record_cold_review()
    try:
        assert_merge_preconditions(
            clear=clear,
            executing_loop_identity="merge-loop",
            ref=PrRef(slug=SLUG, pr_id=PR_ID),
            human_authorized=human_authorized,
        )
    except MergePreconditionError as exc:
        return str(exc)
    return ""


def _keystone_authorizes(*, human_authorized: str = "") -> bool:
    """Run the keystone preconditions over the equivalent substrate CLEAR."""
    refusal = _keystone_refusal(human_authorized=human_authorized)
    # Anti-vacuity: a refusal must be the substrate hold, not an unrelated gate
    # tripping — otherwise "both paths blocked" would agree for the wrong reason.
    assert not refusal or "substrate" in refusal, f"refused for a non-substrate reason: {refusal}"
    return not refusal


class TestSweepHonoursStandingSubstrateAuthorization:
    """#3648: the standing grant lifts the sweep's substrate hold, exactly as it does the keystone's."""

    def test_the_standing_grant_merges_substrate_through_the_sweep(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug(), _standing_grant():
            assert _sweep_merges() is True

    def test_the_presented_authorizer_is_the_grants_owner(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug(), _standing_grant():
            assert _sweep_merges(standing_authorizer=OWNER) is True

    def test_a_presented_id_the_grant_does_not_record_authorizes_nothing(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug(), _standing_grant():
            assert _sweep_merges(standing_authorizer="someone-else") is False

    def test_no_grant_still_holds_substrate(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug():
            assert _sweep_merges() is False

    def test_a_grant_for_another_overlay_holds_substrate(self) -> None:
        _record_cold_review()
        grant = record_substrate_auto_merge_grant("another-overlay", OWNER)
        with _teatree_owns_slug():
            assert _sweep_merges() is False
        grant.delete()

    def test_held_substrate_pr_raises_no_owner_question(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug():
            assert _sweep_merges() is False
        assert DeferredQuestion.objects.count() == 0


class TestColdReviewFloorIsUnmoved:
    """The independent cold-review verdict stays a hard precondition in BOTH paths."""

    def test_sweep_never_merges_substrate_without_a_cold_review_verdict(self) -> None:
        # No ReviewVerdict recorded at the live head — the strongest standing
        # authorization must not merge. This is the floor, not the hold.
        with _teatree_owns_slug(), _standing_grant():
            assert _sweep_merges() is False

    def test_sweep_never_merges_on_a_stale_verdict(self) -> None:
        ReviewVerdict.record(
            pr_id=PR_ID,
            slug=SLUG,
            reviewed_sha="d" * 40,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer",
        )
        with _teatree_owns_slug(), _standing_grant():
            assert _sweep_merges() is False


class TestBothMergePathsAgree:
    """The regression a single-path test cannot catch: one policy, two paths.

    Drives the SAME PR and the SAME configuration through the solo-overlay sweep
    and the keystone/CLEAR path and asserts they reach the same authorization
    decision. The original bug is exactly a disagreement between these two.
    """

    def test_the_standing_grant_authorizes_both_paths(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug(), _standing_grant():
            sweep = _sweep_merges()
            keystone = _keystone_authorizes()
        assert (sweep, keystone) == (True, True)

    def test_no_grant_holds_on_both_paths(self) -> None:
        _record_cold_review()
        with _teatree_owns_slug():
            sweep = _sweep_merges()
            keystone = _keystone_authorizes()
        assert (sweep, keystone) == (False, False)


class TestSharedPolicyFunction:
    """The two paths reuse ONE predicate — pinned directly on the extracted symbols."""

    def test_resolve_overlay_by_repo_identity_prefers_the_owning_overlay(self) -> None:
        with _teatree_owns_slug():
            assert resolve_overlay_by_repo_identity(SLUG, fallback="ignored") == OVERLAY

    def test_resolve_overlay_by_repo_identity_falls_back_to_the_stored_token(self) -> None:
        with _teatree_owns_slug():
            assert resolve_overlay_by_repo_identity("nobody/unclaimed", fallback=OVERLAY) == OVERLAY

    def test_substrate_standing_authorization_reports_the_matching_delegation(self) -> None:
        with _teatree_owns_slug(), _standing_grant():
            authorization = substrate_standing_authorization(overlay_name=OVERLAY, presented_authorizer=OWNER)
        assert authorization.delegated_by == OWNER
        assert bool(authorization) is True

    def test_substrate_standing_authorization_is_empty_without_a_grant(self) -> None:
        with _teatree_owns_slug():
            authorization = substrate_standing_authorization(overlay_name=OVERLAY, presented_authorizer=OWNER)
        assert bool(authorization) is False

    def test_substrate_standing_authorization_on_an_unresolved_overlay_is_empty(self) -> None:
        assert bool(substrate_standing_authorization(overlay_name="  ", presented_authorizer=OWNER)) is False

    def test_solo_overlay_substrate_authorized_reads_the_shared_policy(self) -> None:
        with _teatree_owns_slug(), _standing_grant():
            authorized = solo_overlay_substrate_authorized(pr=_open_pr(), overlay=OVERLAY, presented_authorizer="")
        assert authorized is True

    def test_solo_overlay_substrate_authorized_is_false_without_a_grant(self) -> None:
        with _teatree_owns_slug():
            authorized = solo_overlay_substrate_authorized(pr=_open_pr(), overlay=OVERLAY, presented_authorizer="")
        assert authorized is False
