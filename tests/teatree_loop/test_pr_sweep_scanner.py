"""Tests for :class:`PrSweepScanner` — auto-merge-green-PRs sweep.

The scanner is the structural fix for the "PR sits open for hours after
turning green" failure mode the orchestrator hit on its own merges. It
runs every tick, walks the configured repo list, and merges the PRs
whose ``MergeClear`` row + live CI state pass the BLUEPRINT §17.4.3
pre-conditions. These tests pin every branch of the decision ladder:

* green-and-clean → keystone merge + Slack DM
* draft → skip, no DM
* reviewer changes requested → skip, no DM
* no actionable CLEAR for head SHA → skip
* stale CLEAR (SHA mismatch) → skip
* a failed required check → skip
"""

import datetime as dt
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.models import (
    AutoReviewDispatch,
    BotPing,
    BranchUpdateAttempt,
    Finding,
    MergeableNotified,
    PullRequest,
    Rubric,
    Task,
    Ticket,
    Worktree,
)
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.merge_clear import ClearRequest, MergeClear
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence_self_pr_review import handle_self_pr_review
from teatree.loop.pr_sweep_skip_surface import SURFACE_AFTER_TICKS, record_sweep_outcomes
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, ScanSignal
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher, NullMergeNotifier, SlackMergeNotifier
from teatree.loop.scanners.pr_sweep_branch_update import MAX_BRANCH_UPDATES_PER_TICK
from teatree.loop.scanners.pr_sweep_types import GITLAB_PIPELINE_CHECK_NAME, BoundMergeResult
from teatree.loop.substrate_pinger import NotifyWithFallbackSubstratePinger
from tests._declared_repos import declare, entry
from tests._dispatched_verdicts import dispatched_review_task
from tests._pr_ledger import own_pr

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _non_substrate_changed_paths():
    """Default the solo-overlay substrate gate to a non-substrate diff.

    The solo-overlay no-CLEAR bypass classifies the PR's changed paths live
    (Finding 2). With no real PR behind the fake forge, an unmocked fetch
    returns ``[]`` and the FAIL-SAFE gate holds — so every existing
    merge-path test would now hold. Default the fetch to a known
    non-substrate path; the substrate / fail-safe cases override it with
    their own ``with patch(...)``.
    """
    with patch(
        "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
        return_value=["src/teatree/loop/scanners/pr_sweep.py"],
    ):
        yield


@pytest.fixture(autouse=True)
def _repo_internal_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # The untrusted-public-author rung is exercised by
    # TestUntrustedAuthorPublicRepo; the earlier decision-ladder tests treat
    # the repo as internal so the author gate is a no-op for them (no live
    # visibility probe in the test path).
    monkeypatch.setattr("teatree.core.review.head_provenance.repo_is_internal", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def _the_repository_grants_unattended_merges(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("teatree", SLUG)])


@pytest.fixture(autouse=True)
def _green_head_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", lambda *a, **k: "green")


SLUG = "souliane/teatree"
HEAD = "feedfacecafebabe1234567890abcdef12345678"
STALE = "deadbeef00000000000000000000000000000000"
MAIN_SHA = "abcdef1234567890abcdef1234567890abcdef12"
SELF_LOGIN = "souliane"
COLLEAGUE_LOGIN = "a-teammate"
# The shape: a hold, then a STRICTLY later merge_safe from another identity.
# Pinned so recording-order assertions stay deterministic.
_HOLD_AT = dt.datetime(2026, 6, 19, 1, 34, 32, tzinfo=dt.UTC)
_LATER_MERGE_SAFE_AT = dt.datetime(2026, 6, 19, 2, 5, 36, tzinfo=dt.UTC)


@contextmanager
def _head_pipeline(verdict: str) -> Generator[None]:
    with patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value=verdict):
        yield


def _issue_clear(*, pr_id: int = 33, sha: str = HEAD) -> MergeClear:
    return MergeClear.issue(
        ClearRequest(
            pr_id=pr_id,
            slug=SLUG,
            reviewed_sha=sha,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="logic",
        )
    )


def _issue_substrate_clear(*, pr_id: int = 33, sha: str = HEAD) -> MergeClear:
    return MergeClear.issue(
        ClearRequest(
            pr_id=pr_id,
            slug=SLUG,
            reviewed_sha=sha,
            reviewer_identity="cold-reviewer",
            gh_verify_result="green",
            blast_class="substrate",
        )
    )


# ast-grep-ignore: ac-django-no-complexity-suppressions
def _open_pr(  # noqa: PLR0913 — test helper: each kwarg maps 1:1 to a PrSummary field the cases vary.
    *,
    pr_id: int = 33,
    head: str = HEAD,
    is_draft: bool = False,
    changes_requested: bool = False,
    behind_main: bool = False,
    author: str = SELF_LOGIN,
    same_repo: bool | None = None,
    owned: bool = True,
) -> PrSummary:
    if owned:
        own_pr(SLUG, pr_id)
    return PrSummary(
        slug=SLUG,
        number=pr_id,
        head_sha=head,
        is_draft=is_draft,
        has_changes_requested=changes_requested,
        url=f"https://gitlab.com/{SLUG}/-/merge_requests/{pr_id}",
        title=f"PR {pr_id}",
        behind_main=behind_main,
        author=author,
        same_repo=same_repo,
    )


def _conflicted_pr(*, pr_id: int = 33) -> PrSummary:
    return replace(_open_pr(pr_id=pr_id), is_conflicted=True)


def _record_cold_review(
    *,
    pr_id: int = 33,
    sha: str = HEAD,
    reviewer: str = "cold-reviewer",
    at: dt.datetime | None = None,
) -> ReviewVerdict:
    return _record_verdict(pr_id=pr_id, sha=sha, verdict="merge_safe", reviewer=reviewer, at=at)


def _record_hold(
    *,
    pr_id: int = 33,
    sha: str = HEAD,
    reviewer: str = "cold-reviewer",
    at: dt.datetime | None = None,
) -> ReviewVerdict:
    return _record_verdict(pr_id=pr_id, sha=sha, verdict="hold", reviewer=reviewer, at=at)


def _record_verdict(*, pr_id: int, sha: str, verdict: str, reviewer: str, at: dt.datetime | None) -> ReviewVerdict:
    """Record one verdict, optionally pinning ``recorded_at`` for ordering cases."""
    row = ReviewVerdict.record(
        pr_id=pr_id,
        slug=SLUG,
        reviewed_sha=sha,
        verdict=verdict,
        reviewer_identity=reviewer,
        task=dispatched_review_task(slug=SLUG, pr_id=pr_id, sha=sha),
    )
    if at is not None:
        ReviewVerdict.objects.filter(pk=row.pk).update(recorded_at=at)
        row.refresh_from_db()
    return row


@dataclass(slots=True)
class FakePrApiClient:
    """Mock ``PrApiClient`` — captures calls so tests assert side effects."""

    prs_by_slug: dict[str, list[PrSummary]] = field(default_factory=dict)
    bound_merge_succeeds: bool = True
    #: The ``str(exc)`` a refused ``merge_pr_bound`` carries —
    #: empty reproduces the pre-fix "no text at all" shape.
    refusal_text: str = ""
    waiting: bool = False
    merge_pr_calls: list[tuple[str, int, str]] = field(default_factory=list)
    update_branch_calls: list[tuple[str, int, str]] = field(default_factory=list)
    update_branch_succeeds: bool = True
    #: F5.8: slugs whose ``list_open_prs`` raises a recoverable ScannerError
    #: (auth / rate-limit), used to prove the sweep records-and-continues.
    scanner_error_slugs: frozenset[str] = frozenset()

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        if slug in self.scanner_error_slugs:
            raise ScannerError(scanner="pr_sweep", error_class=ScannerErrorClass.AUTH, detail=f"401 on {slug}")
        return list(self.prs_by_slug.get(slug, ()))

    def merge_pr_bound(self, *, slug: str, pr_id: int, expected_head_oid: str) -> BoundMergeResult:
        self.merge_pr_calls.append((slug, pr_id, expected_head_oid))
        if self.bound_merge_succeeds:
            return BoundMergeResult(merged=True, merged_sha=MAIN_SHA)
        return BoundMergeResult(merged=False, refusal=self.refusal_text, waiting=self.waiting)

    def update_pr_branch(self, *, slug: str, pr_id: int, expected_head_oid: str) -> bool:
        self.update_branch_calls.append((slug, pr_id, expected_head_oid))
        return self.update_branch_succeeds


@dataclass(slots=True)
class FakeKeystone:
    """Mock ``MergeKeystone`` — fixed reply for the merge call."""

    merged: bool = True
    merged_sha: str = MAIN_SHA
    error: str = ""
    escalation_kind: str = ""
    standing_delegation_by: str = ""
    calls: list[int] = field(default_factory=list)
    #: (clear_id, presented human_authorized) per call, pinning what the sweep presents.
    authorized_calls: list[tuple[int, str]] = field(default_factory=list)

    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        self.calls.append(clear_id)
        self.authorized_calls.append((clear_id, human_authorized))
        return self.merged, self.merged_sha, self.error, self.escalation_kind, self.standing_delegation_by


@dataclass(slots=True)
class FakeSubstratePinger:
    """Mock ``SubstratePinger`` — records every (text, idempotency_key) ping."""

    calls: list[tuple[str, str]] = field(default_factory=list)

    def ping(self, *, text: str, idempotency_key: str) -> None:
        self.calls.append((text, idempotency_key))


@dataclass(slots=True)
class FakeReviewDispatcher:
    """Mock ``ReviewDispatcher`` — records every enqueue call."""

    calls: list[tuple[str, int, str, str, str]] = field(default_factory=list)
    returns: bool = True

    def enqueue(self, *, slug: str, pr_id: int, head_sha: str, pr_url: str, overlay: str) -> bool:
        self.calls.append((slug, pr_id, head_sha, pr_url, overlay))
        return self.returns


# ast-grep-ignore: ac-django-no-complexity-suppressions
def _scanner(  # noqa: PLR0913 — test helper: each kwarg maps 1:1 to a PrSweepScanner constructor flag the cases vary.
    *,
    api: FakePrApiClient,
    keystone: FakeKeystone,
    notifier: NullMergeNotifier | None = None,
    repos: tuple[str, ...] = (SLUG,),
    solo_overlay: bool = False,
    solo_repos: frozenset[str] = frozenset(),
    auto_review_dispatch: bool = False,
    dispatcher: FakeReviewDispatcher | None = None,
    self_identities: tuple[str, ...] = (SELF_LOGIN,),
    substrate_pinger: FakeSubstratePinger | None = None,
    substrate_standing_authorizer: str = "",
) -> tuple[PrSweepScanner, NullMergeNotifier]:
    notifier = notifier or NullMergeNotifier()
    return (
        PrSweepScanner(
            repos=repos,
            api=api,
            keystone=keystone,
            notifier=notifier,
            overlay="teatree",
            solo_overlay=solo_overlay,
            solo_repos=solo_repos,
            auto_review_dispatch=auto_review_dispatch,
            review_dispatcher=dispatcher,
            self_identities=self_identities,
            substrate_pinger=substrate_pinger,
            substrate_standing_authorizer=substrate_standing_authorizer,
        ),
        notifier,
    )


class TestGreenAndClean:
    def test_green_clean_pr_with_actionable_clear_merges(self) -> None:
        clear = _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == [int(clear.pk)]
        assert [s.kind for s in signals] == ["pr_sweep.merged"]
        assert notifier.calls == [(SLUG, 33, MAIN_SHA)]
        payload = signals[0].payload
        assert payload["merged"] is True
        assert payload["reason"] == "all_green"
        assert payload["overlay"] == "teatree"

    def test_signal_carries_slug_and_pr_id_for_logging(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        signals = scanner.scan()

        assert signals[0].payload["slug"] == SLUG
        assert signals[0].payload["pr_id"] == 33


class TestUnreportedHeadOnPublicRepo:
    """A head the forge did not place holds on a public repository, whoever wrote it; the author never decides."""

    def test_an_unreported_head_skips_before_the_clear_and_never_merges(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=SELF_LOGIN, same_repo=None)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        with patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False):
            signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert signals[0].payload["reason"] == "head_provenance_unread_public_repo"

    def test_the_solo_overlay_fallback_is_closed_for_an_unreported_head(self) -> None:
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author="someone-in-no-list", same_repo=None)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        with patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False):
            signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert keystone.calls == []
        assert signals[0].payload["reason"] == "head_provenance_unread_public_repo"

    def test_a_same_project_head_by_an_author_in_no_list_merges_on_a_public_repository(self) -> None:
        clear = _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=SELF_LOGIN, same_repo=True)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone)

        with patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False):
            signals = scanner.scan()

        assert keystone.calls == [int(clear.pk)]
        assert signals[0].payload["reason"] == "all_green"


class TestForkAlwaysHolds:
    """The rung: a FORK PR always holds for a human, whoever wrote it."""

    def test_trusted_author_fork_skips_before_clear_and_never_merges(self) -> None:
        # An actionable CLEAR exists, yet the fork provenance rung fires first, so the keystone is never called.
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=SELF_LOGIN, same_repo=False)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        with patch("teatree.core.review.head_provenance.repo_is_internal", return_value=False):
            signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert signals[0].payload["reason"] == "fork_requires_human_approval"

    def test_same_repo_bot_passes_the_rung_and_arms_review(self) -> None:
        # A same-repo bot PR (not an operator identity) is trusted provenance, so
        # the solo cold-review arm covers it — else it never gains the merge_safe
        # verdict the sweep merges on.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author="project_9_bot", same_repo=True)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(
            api=api,
            keystone=keystone,
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
        )

        signals = scanner.scan()

        assert dispatcher.calls == [(SLUG, 33, HEAD, f"https://gitlab.com/{SLUG}/-/merge_requests/33", "teatree")]
        assert signals[0].payload["reason"] == "solo_overlay_no_review"
        assert signals[0].payload["review_dispatched"] is True

    def test_same_repo_bot_with_merge_safe_verdict_merges(self) -> None:
        # Provenance trusted (same-repo) + a recorded independent merge_safe verdict
        # at the live head ⇒ the solo bypass merges the bot PR.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author="project_9_bot", same_repo=True)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert [s.kind for s in signals] == ["pr_sweep.merged"]
        assert signals[0].payload["reason"] == "solo_overlay_no_clear"


class TestEverySkipCarriesThePrUrl:
    """A skip signal without the url makes the aged-skip DM unactionable.

    ``with_ci_context`` stamped the url on the CI-verdict skips only, so a PR held on
    ``draft`` / ``changes_requested`` / fork provenance / ``no_clear_for_head`` reached
    the owner as ``no URL recorded`` — a page the reader has to resolve by hand.
    """

    def _skip_signal(self, pr: PrSummary) -> ScanSignal:
        api = FakePrApiClient(prs_by_slug={SLUG: [pr]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())
        signal = scanner.scan()[0]
        assert signal.kind == "pr_sweep.skip"
        return signal

    def test_a_draft_skip_carries_the_url(self) -> None:
        _issue_clear()
        signal = self._skip_signal(_open_pr(is_draft=True))

        assert signal.payload["reason"] == "draft"
        assert signal.payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"

    def test_a_changes_requested_skip_carries_the_url(self) -> None:
        _issue_clear()
        signal = self._skip_signal(_open_pr(changes_requested=True))

        assert signal.payload["reason"] == "changes_requested"
        assert signal.payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"

    def test_a_fork_provenance_skip_carries_the_url(self) -> None:
        _issue_clear()
        signal = self._skip_signal(_open_pr(same_repo=False))

        assert signal.payload["reason"] == "fork_requires_human_approval"
        assert signal.payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"

    def test_a_no_clear_for_head_skip_carries_the_url(self) -> None:
        signal = self._skip_signal(_open_pr(author=COLLEAGUE_LOGIN))

        assert signal.payload["reason"] == "no_clear_for_head"
        assert signal.payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"


class TestSkipPaths:
    def test_draft_pr_is_skipped_without_keystone_call(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(is_draft=True)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == []
        assert notifier.calls == []
        assert [s.kind for s in signals] == ["pr_sweep.skip"]
        assert signals[0].payload["reason"] == "draft"

    def test_changes_requested_review_blocks_merge(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(changes_requested=True)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == []
        assert signals[0].payload["reason"] == "changes_requested"

    def test_no_clear_for_head_skips_without_dm(self) -> None:
        # A COLLEAGUE's open PR with no CLEAR is a pure silent skip — the
        # mergeable-DM flag is scoped to the operator's OWN PRs, so a
        # colleague's PR never DMs (it is theirs to merge).
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=COLLEAGUE_LOGIN)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == []
        assert notifier.calls == []
        assert notifier.flag_calls == []
        assert signals[0].payload["reason"] == "no_clear_for_head"

    def test_clear_for_stale_sha_does_not_match_current_head(self) -> None:
        # A stale-SHA CLEAR is treated as absent regardless of author; a
        # colleague PR keeps this on the pure skip path so the assertion
        # pins the stale-CLEAR=absent logic, not the own-PR mergeable flag.
        _issue_clear(sha=STALE)
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(head=HEAD, author=COLLEAGUE_LOGIN)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == []
        assert signals[0].payload["reason"] == "no_clear_for_head"

    def test_a_failed_required_check_blocks_merge(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone)

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert keystone.calls == []
        assert signals[0].payload["reason"] == "ci_red"


class TestUnreadableRequiredContexts:
    def test_an_unreadable_required_context_read_skips_closed(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone)

        with _head_pipeline("unreadable"):
            signals = scanner.scan()

        assert keystone.calls == []
        assert signals[0].payload["reason"] == "required_checks_indeterminate"


class TestKeystoneRefusal:
    def test_keystone_refusal_does_not_escalate_to_a_raw_merge(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="head moved", merged_sha="")
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        # A keystone refusal blocks; there is no raw merge escalation.
        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert signals[0].kind == "pr_sweep.blocked"
        assert "head moved" in signals[0].payload["reason"]

    def test_a_keystone_refusal_that_names_no_reason_is_reported_as_keystone_refused(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="", merged_sha="")
        scanner, _ = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.blocked"
        assert signals[0].payload["reason"] == "keystone_refused"

    def test_keystone_reports_live_critic_as_waiting(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="critic running", escalation_kind="awaiting_critic")
        scanner, _ = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.waiting_on_critic"
        assert api.merge_pr_calls == []

    def test_a_request_waiting_for_its_review_note_is_in_flight_and_flags_nobody(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        refusal = f"{SLUG}#1 waits for its code review note: no published code review note names the head"
        keystone = FakeKeystone(merged=False, error=refusal, escalation_kind="awaiting_review_note")
        scanner, notifier = _scanner(api=api, keystone=keystone)

        [signal] = scanner.scan()

        assert (signal.kind, signal.payload["reason"]) == ("pr_sweep.waiting_on_critic", refusal)
        assert notifier.flag_calls == []

    def test_a_request_that_joined_the_merge_train_is_in_flight_not_blocked(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="joined the merge train", escalation_kind="merge_train")
        scanner, _ = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.waiting_on_critic"
        assert api.merge_pr_calls == []


class TestStaleBaseMergeUpdate:
    """A required red at a STALE base is an UNKNOWN verdict, so the sweep updates.

    A pipeline rerun re-tests the run's pinned merge commit (the OLD base), so a
    check that went red before a fix landed on ``main`` can never go green by a
    rerun. What makes the verdict unreliable is the moved base, not which check
    failed. The sweep applies the merge-update; a branch that is already
    UP-TO-DATE keeps its own red verdict, which is what stops a broken PR from
    being update-looped.
    """

    def test_a_red_head_pipeline_on_a_behind_branch_is_merge_updated(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(behind_main=True)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert keystone.calls == []
        assert api.update_branch_calls == [(SLUG, 33, HEAD)]
        assert signals[0].kind == "pr_sweep.branch_updated"
        assert signals[0].payload["decision"] == "branch_updated"
        assert signals[0].payload["reason"] == "stale_base_merge_updated"
        assert notifier.flag_calls == []

    def test_genuine_test_failure_on_current_base_stays_ci_red(self) -> None:
        """The anti-update-loop bound: an UP-TO-DATE branch's red is its own verdict."""
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(behind_main=False)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert keystone.calls == []
        assert api.update_branch_calls == []
        assert signals[0].payload["reason"] == "ci_red"
        assert notifier.flag_calls == []

    def test_pending_ci_on_behind_branch_is_never_merge_updated(self) -> None:
        """``ci_pending`` is not a stale-base reason — a running check has no verdict yet."""
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(behind_main=True)]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        with _head_pipeline("pending"):
            signals = scanner.scan()

        assert api.update_branch_calls == []
        assert signals[0].payload["reason"] == "ci_pending"
        assert notifier.flag_calls == []


class TestStaleBaseMergeUpdateBounds:
    """The three bounds that keep a broken PR from being update-looped.

    Every refusal degrades to the earlier ``needs_branch_update`` flag, so a
    remedy the sweep declines to apply is surfaced for a human rather than
    dropped.
    """

    @pytest.fixture(autouse=True)
    def _red_head_pipeline(self) -> Generator[None]:
        with _head_pipeline("failed"):
            yield

    @staticmethod
    def _behind_red_pr(*, pr_id: int = 33, head: str = HEAD, author: str = SELF_LOGIN) -> PrSummary:
        return _open_pr(pr_id=pr_id, head=head, behind_main=True, author=author)

    def test_colleague_pr_is_flagged_never_pushed_to(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [self._behind_red_pr(author=COLLEAGUE_LOGIN)]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        signals = scanner.scan()

        assert api.update_branch_calls == []
        assert signals[0].kind == "pr_sweep.needs_branch_update"
        assert notifier.flag_calls == [(SLUG, 33, "needs_branch_update", _open_pr().url)]

    def test_same_head_is_attempted_once_across_ticks(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [self._behind_red_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        first = scanner.scan()
        second = scanner.scan()

        assert api.update_branch_calls == [(SLUG, 33, HEAD)]
        assert first[0].payload["decision"] == "branch_updated"
        assert second[0].payload["decision"] == "needs_branch_update"

    def test_new_head_re_arms_the_update(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [self._behind_red_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())
        scanner.scan()

        api.prs_by_slug[SLUG] = [self._behind_red_pr(head=STALE)]
        signals = scanner.scan()

        assert api.update_branch_calls == [(SLUG, 33, HEAD), (SLUG, 33, STALE)]
        assert signals[0].payload["decision"] == "branch_updated"

    def test_per_tick_cap_flags_the_overflow(self) -> None:
        over_cap = MAX_BRANCH_UPDATES_PER_TICK + 1
        prs = [self._behind_red_pr(pr_id=33 + i, head=f"{i:040d}") for i in range(over_cap)]
        api = FakePrApiClient(prs_by_slug={SLUG: prs})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        signals = scanner.scan()

        decisions = [s.payload["decision"] for s in signals]
        assert decisions == ["branch_updated"] * MAX_BRANCH_UPDATES_PER_TICK + ["needs_branch_update"]
        assert len(api.update_branch_calls) == MAX_BRANCH_UPDATES_PER_TICK

    def test_budget_resets_between_ticks(self) -> None:
        prs = [self._behind_red_pr(pr_id=33 + i, head=f"{i:040d}") for i in range(MAX_BRANCH_UPDATES_PER_TICK)]
        api = FakePrApiClient(prs_by_slug={SLUG: prs})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())
        scanner.scan()

        api.prs_by_slug[SLUG] = [self._behind_red_pr(pr_id=9001, head=f"{9001:040d}")]
        signals = scanner.scan()

        assert signals[0].payload["decision"] == "branch_updated"

    def test_refused_update_is_flagged_and_not_retried(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [self._behind_red_pr()]}, update_branch_succeeds=False)
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        first = scanner.scan()
        scanner.scan()

        assert api.update_branch_calls == [(SLUG, 33, HEAD)]
        assert first[0].payload["decision"] == "needs_branch_update"
        assert notifier.flag_calls == [(SLUG, 33, "needs_branch_update", _open_pr().url)] * 2

    def test_api_error_degrades_to_the_flag(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [self._behind_red_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        with patch.object(FakePrApiClient, "update_pr_branch", side_effect=RuntimeError("boom")):
            signals = scanner.scan()

        assert signals[0].payload["decision"] == "needs_branch_update"

    def test_ledger_error_degrades_to_the_flag(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [self._behind_red_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        with patch.object(BranchUpdateAttempt, "claim", side_effect=RuntimeError("db down")):
            signals = scanner.scan()

        assert api.update_branch_calls == []
        assert signals[0].payload["decision"] == "needs_branch_update"


class TestMultiRepo:
    def test_a_solo_repo_merges_on_its_verdict_while_a_non_solo_sibling_keeps_the_clear_path(self) -> None:
        other = "example-org/example-repo"
        _record_cold_review()
        ReviewVerdict.record(
            pr_id=147,
            slug=other,
            reviewed_sha=HEAD,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer",
            task=dispatched_review_task(slug=other, pr_id=147, sha=HEAD),
        )
        own_pr(other, 147)
        pr_b = PrSummary(
            slug=other,
            number=147,
            head_sha=HEAD,
            is_draft=False,
            has_changes_requested=False,
            url=f"https://gitlab.com/{other}/-/merge_requests/147",
            author=SELF_LOGIN,
        )
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()], other: [pr_b]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), repos=(SLUG, other), solo_repos=frozenset({SLUG.casefold()})
        )

        signals = scanner.scan()

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert [s.payload["slug"] for s in signals if s.kind == "pr_sweep.merged"] == [SLUG]

    def test_sweep_walks_each_configured_repo(self) -> None:
        other = "example-org/example-repo"
        _issue_clear()
        pr_a = _open_pr()
        pr_b = PrSummary(
            slug=other,
            number=147,
            head_sha=HEAD,
            is_draft=True,
            has_changes_requested=False,
        )
        api = FakePrApiClient(prs_by_slug={SLUG: [pr_a], other: [pr_b]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, repos=(SLUG, other))

        signals = scanner.scan()

        kinds = [s.kind for s in signals]
        assert kinds == ["pr_sweep.merged", "pr_sweep.skip"]
        assert signals[1].payload["slug"] == other
        assert signals[1].payload["reason"] == "draft"

    def test_scanner_error_mid_pass_preserves_earlier_merge_signals(self) -> None:
        # F5.8: repo A merges a PR (producing a signal with a real side effect),
        # then repo B's list hits an auth failure. The pass must NOT re-raise and
        # discard repo A's merge signal — the merge already happened.
        other = "example-org/example-repo"
        _issue_clear()
        api = FakePrApiClient(
            prs_by_slug={SLUG: [_open_pr()]},
            scanner_error_slugs=frozenset({other}),
        )
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, repos=(SLUG, other))

        signals = scanner.scan()

        assert [s.kind for s in signals] == ["pr_sweep.merged"]
        assert keystone.calls  # the merge for repo A actually ran

    def test_scanner_error_with_no_signals_still_raises_for_dispatcher(self) -> None:
        # F5.8: when the pass produced NO signals, the recoverable error must still
        # surface to the dispatcher so a sustained auth failure is recorded.
        api = FakePrApiClient(scanner_error_slugs=frozenset({SLUG}))
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, repos=(SLUG,))

        with pytest.raises(ScannerError):
            scanner.scan()


class TestSoloOverlayBypassesClearGate:
    """Solo-overlay bypass — green PRs merge via the bound merge when no CLEAR exists.

    A solo overlay (single-author repo opted into auto + no-human-approval-to-merge)
    cannot issue a CLEAR for its own PRs — the maker/reviewer is the same identity, and
    ``MergeClear.issue`` refuses self-attested CLEARs. The scanner must still merge
    green+mergeable+clean PRs on those overlays via the SHA-bound merge;
    refusing on ``no_clear_for_head`` makes the sweep silently no-op on the dogfood
    overlay.
    """

    def test_solo_overlay_with_cold_review_but_no_clear_merges_via_the_bound_merge(self) -> None:
        # No CLEAR (the dogfood case) but a recorded independent cold-review — the
        # solo bypass skips the per-diff CLEAR, never the cold-review requirement.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert keystone.calls == []  # CLEAR-keystone never invoked
        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]  # the bound-merge fallback fired
        assert notifier.calls == [(SLUG, 33, MAIN_SHA)]
        assert notifier.flag_calls == []
        assert [s.kind for s in signals] == ["pr_sweep.merged"]
        assert signals[0].payload["reason"] == "solo_overlay_no_clear"

    def test_solo_overlay_still_skips_draft_prs(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(is_draft=True)]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert signals[0].payload["reason"] == "draft"

    def test_solo_overlay_still_skips_on_changes_requested(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(changes_requested=True)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert signals[0].payload["reason"] == "changes_requested"

    def test_solo_overlay_still_skips_on_ci_red(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert signals[0].payload["reason"] == "ci_red"

    def test_solo_overlay_prefers_existing_clear_when_one_was_issued(self) -> None:
        # When a CLEAR exists (e.g. a colleague did review the solo overlay anyway),
        # the keystone path wins so the audit row gets written through the canonical
        # transition. The fallback is only for the no-CLEAR case.
        clear = _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert keystone.calls == [int(clear.pk)]
        assert api.merge_pr_calls == []  # keystone took it, no bound-merge fallback
        assert signals[0].payload["reason"] == "all_green"

    def test_solo_overlay_bound_merge_failure_emits_blocked_signal(self) -> None:
        # Regression: the refusal text from ``MergePreconditionError`` must
        # surface in the reason, not the opaque ``solo_overlay_gh_fallback_failed``
        # label that discarded it.
        _record_cold_review()
        api = FakePrApiClient(
            prs_by_slug={SLUG: [_open_pr()]},
            bound_merge_succeeds=False,
            refusal_text="no rubric is recorded for this ticket",
        )
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert notifier.calls == []
        assert signals[0].kind == "pr_sweep.blocked"
        assert signals[0].payload["reason"] == "solo_overlay_merge_refused: no rubric is recorded for this ticket"

    def test_solo_overlay_reports_live_critic_as_waiting(self) -> None:
        _record_cold_review()
        api = FakePrApiClient(
            prs_by_slug={SLUG: [_open_pr()]},
            bound_merge_succeeds=False,
            refusal_text="critic running",
            waiting=True,
        )
        scanner, _ = _scanner(api=api, keystone=FakeKeystone(), solo_overlay=True)

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.waiting_on_critic"

    def test_collaborative_overlay_default_never_auto_merges_on_no_clear(self) -> None:
        # Anti-vacuous: without solo_overlay, the CLEAR contract stays in force —
        # the sweep NEVER auto-merges an uncleared PR. An own green+clean PR now
        # DMs "mergeable, ready to request review" (notify-only) instead of a
        # silent skip; the no-merge guarantee is unchanged.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=False)

        signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == []  # never auto-merged
        assert notifier.calls == []  # not a merge announcement
        assert signals[0].kind == "pr_sweep.flag_mergeable"
        assert signals[0].payload["reason"] == "mergeable_awaiting_review"


class TestSoloOverlayRequiresIndependentColdReview:
    """Gap A: the solo-overlay bypass must require a recorded cold-review.

    The bypass skips only the per-diff CLEAR — never the maker≠checker
    boundary. A green+clean solo-overlay PR with NO recorded independent
    ``ReviewVerdict`` is NOT auto-merged; the scanner emits a flag-level
    signal so the only-identity-on-the-repo maker can never self-merge.
    """

    def test_green_solo_overlay_pr_with_no_cold_review_is_not_merged_and_flags(self) -> None:
        # CI-green, no CLEAR, no recorded cold-review — the maker-self-merge hole.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert keystone.calls == []
        assert api.merge_pr_calls == []  # the auto-merge was refused
        assert notifier.calls == []  # no merge DM
        assert notifier.flag_calls == [
            (SLUG, 33, "no_independent_review", f"https://gitlab.com/{SLUG}/-/merge_requests/33")
        ]
        assert [s.kind for s in signals] == ["pr_sweep.flag_no_review"]
        assert signals[0].payload["reason"] == "solo_overlay_no_review"
        assert signals[0].payload["merged"] is False
        assert signals[0].payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"

    def test_cold_review_for_stale_sha_does_not_authorize_merge(self) -> None:
        # A recorded verdict against a tree the PR has moved off cannot vouch for
        # the live head — the stale row is treated as absent and the PR is flagged.
        _record_cold_review(sha=STALE)
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(head=HEAD)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert signals[0].kind == "pr_sweep.flag_no_review"

    def test_lone_hold_is_flagged_as_held_and_armed_once_for_a_review_that_can_answer_it(self) -> None:
        # A recorded HOLD is not a merge-safe verdict — it must not unlock the bypass.
        # And it is not "no independent review" either: a reviewer looked and said no,
        # so the flag names the hold and one answering review is armed over it.
        # It is not a DISAGREEMENT either: one verdict, nobody contesting it — this is
        # the ordinary outcome of every cold review that holds, so it carries its own
        # reason rather than the owner DM claiming two reviewers who do not exist.
        dispatcher = FakeReviewDispatcher()
        hold = _record_hold(reviewer="cold-reviewer")
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(
            api=api, keystone=keystone, solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert signals[0].kind == "pr_sweep.flag_held"
        assert signals[0].payload["reason"] == "hold_at_head"
        assert signals[0].payload["held_verdicts"] == [[hold.pk, "cold-reviewer"]]
        assert signals[0].payload["authorizing_verdict"] is None
        assert signals[0].payload["review_dispatched"] is True
        assert notifier.flag_details == [f"holding: #{hold.pk} cold-reviewer"]
        assert dispatcher.calls == [(SLUG, 33, HEAD, f"https://gitlab.com/{SLUG}/-/merge_requests/33", "teatree")]

    @staticmethod
    def _self_review_that_held(*findings: Finding) -> ReviewVerdict:
        pr = _open_pr()
        task = handle_self_pr_review(
            DispatchAction(
                kind="agent",
                zone="t3:reviewer",
                detail="self-PR review",
                payload={"slug": SLUG, "pr_id": pr.number, "head_sha": HEAD, "pr_url": pr.url, "overlay": "teatree"},
            )
        )
        assert task is not None
        assert not AutoReviewDispatch.objects.exists()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        return ReviewVerdict.record(
            pr_id=pr.number,
            slug=SLUG,
            reviewed_sha=HEAD,
            verdict="hold",
            reviewer_identity="cold-reviewer",
            findings=list(findings),
        )

    def test_a_hold_on_the_plan_alone_that_a_self_review_left_is_not_armed_over(self) -> None:
        self._self_review_that_held(
            Finding(severity="major", kind="blocking", summary="the rows grade the plan", basis="planning")
        )
        scanner, _ = _scanner(
            api=FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]}),
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=AutoReviewTaskDispatcher(),
        )

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.flag_held"
        assert signals[0].payload["review_dispatched"] is False
        assert not AutoReviewDispatch.objects.exists()
        assert not Task.objects.filter(phase="reviewing", status=Task.Status.PENDING).exists()

    def test_a_hold_on_code_that_a_self_review_left_is_armed_once_for_an_answering_review(self) -> None:
        hold = self._self_review_that_held(
            Finding(severity="major", kind="blocking", summary="the loop never ends", file="src/a.py", line=3)
        )
        scanner, _ = _scanner(
            api=FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]}),
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=AutoReviewTaskDispatcher(),
        )

        signals = scanner.scan()
        scanner.scan()

        assert signals[0].payload["review_dispatched"] is True
        task = Task.objects.get(phase="reviewing", status=Task.Status.PENDING)
        assert f"ASSIGNED as `{assigned_reviewer_identity(33)}-answered-{hold.pk}`" in task.execution_reason

    def test_contested_hold_at_head_is_not_auto_merged(self) -> None:
        # Two reviewers ran concurrently on ONE unchanged tree
        # and disagreed. The later ``merge_safe`` once let the no-CLEAR bypass merge
        # over an active HOLD. Every hold at the head now blocks the merge.
        hold = _record_hold(reviewer="cold-reviewer-a", at=_HOLD_AT)
        allow = _record_cold_review(reviewer="cold-reviewer-b", at=_LATER_MERGE_SAFE_AT)
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert api.merge_pr_calls == []  # the contested head was NOT merged
        assert notifier.calls == []  # and no merge was announced
        assert signals[0].kind == "pr_sweep.flag_held"
        assert signals[0].payload["merged"] is False
        assert signals[0].payload["authorizing_verdict"] == [allow.pk, "cold-reviewer-b"]
        assert notifier.flag_calls == [
            (SLUG, 33, "contested_hold_at_head", f"https://gitlab.com/{SLUG}/-/merge_requests/33")
        ]
        # The DM names WHICH two disagreed rather than asserting a disagreement.
        assert notifier.flag_details == [
            f"holding: #{hold.pk} cold-reviewer-a; merge_safe: #{allow.pk} cold-reviewer-b"
        ]

    def test_stale_hold_does_not_block_the_fixed_head(self) -> None:
        # Anti-vacuity: the guard is head-scoped, not "any hold this PR ever had".
        # A hold against a tree the PR has moved off is exactly what pushing a fix
        # is supposed to clear — that head merges.
        _record_hold(sha=STALE, reviewer="cold-reviewer-a")
        _record_cold_review(sha=HEAD, reviewer="cold-reviewer-b")
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(head=HEAD)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert signals[0].kind == "pr_sweep.merged"

    def test_merged_signal_names_the_verdict_that_authorised_it(self) -> None:
        # Acceptance 3: ``reason=solo_overlay_no_clear`` records that no CLEAR
        # existed but not what was relied on instead, so an audit of a no-CLEAR merge
        # could not answer WHICH review authorised it from the record.
        allow = _record_cold_review(reviewer="cold-reviewer-b")
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.merged"
        assert signals[0].payload["reason"] == "solo_overlay_no_clear"
        assert signals[0].payload["authorizing_verdict"] == [allow.pk, "cold-reviewer-b"]

    def test_same_reviewer_pass_leaves_own_hold_active(self) -> None:
        _record_hold(reviewer="cold-reviewer-a", at=_HOLD_AT)
        _record_cold_review(reviewer="cold-reviewer-a", at=_LATER_MERGE_SAFE_AT)
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert signals[0].kind == "pr_sweep.flag_held"

    def test_collaborative_overlay_unaffected_by_cold_review_gate(self) -> None:
        # Anti-vacuous: the cold-review gate is solo-overlay-only. A non-solo
        # overlay with a recorded cold-review NEVER auto-merges — the gate did
        # not silently turn the collaborative default into a bypass. (The own
        # green PR now flags mergeable, notify-only; no merge happens.)
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=False)

        signals = scanner.scan()

        assert api.merge_pr_calls == []  # never auto-merged on a collaborative overlay
        assert signals[0].kind == "pr_sweep.flag_mergeable"


class TestAutoReviewDispatch:
    """flag_no_review on a full-autonomy overlay enqueues ONE claimable review task.

    The structural fix for "own CI-green PR sits open because nothing dispatches
    the cold review". When the scanner refuses to self-merge (no independent
    verdict) AND ``auto_review_dispatch`` is on, it enqueues a deduped reviewing
    task whose recorded verdict the NEXT sweep merges on. Red CI / conflict /
    draft never reach this path (the sweep already skips those). A
    human-approval-required overlay (``solo_overlay=False``) never reaches
    ``_flag_no_review`` at all, so it never enqueues.
    """

    def test_three_recorded_reviews_surface_limit_without_dispatch(self) -> None:
        pr = _open_pr()
        for digit in "abc":
            _record_hold(sha=digit * 40)
        dispatcher = FakeReviewDispatcher()
        keystone = FakeKeystone()
        scanner, _ = _scanner(
            api=FakePrApiClient(prs_by_slug={SLUG: [pr]}),
            keystone=keystone,
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
        )
        with patch("teatree.core.review.review_arming.notify_user"):
            signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["reason"] == "review_rounds_exhausted"
        assert signals[0].payload["review_dispatched"] is False
        assert dispatcher.calls == []
        assert keystone.calls == []

    def test_flag_no_review_enqueues_one_review_task_when_armed(self) -> None:
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == [(SLUG, 33, HEAD, f"https://gitlab.com/{SLUG}/-/merge_requests/33", "teatree")]
        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["review_dispatched"] is True

    def test_no_dispatch_when_flag_disabled(self) -> None:
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=False, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload.get("review_dispatched") is False

    def test_disabled_auto_review_does_not_surface_a_review_cap(self) -> None:
        pr = _open_pr()
        for digit in "abc":
            _record_hold(sha=digit * 40)
        scanner, _ = _scanner(
            api=FakePrApiClient(prs_by_slug={SLUG: [pr]}),
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=False,
        )
        with patch("teatree.core.review.review_arming.notify_user") as notify:
            signals = scanner.scan()

        assert signals[0].payload["reason"] == "solo_overlay_no_review"
        notify.assert_not_called()

    def test_flag_on_but_no_dispatcher_does_not_dispatch(self) -> None:
        # Defensive: armed but no dispatcher wired -> not dispatched, no crash.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=None
        )

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["review_dispatched"] is False

    def test_dedup_dispatcher_returns_false_marks_not_dispatched(self) -> None:
        # The dispatcher reports "already armed for this head" (dedup) — the
        # signal records review_dispatched=False so a re-tick is a no-op.
        dispatcher = FakeReviewDispatcher(returns=False)
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == [(SLUG, 33, HEAD, f"https://gitlab.com/{SLUG}/-/merge_requests/33", "teatree")]
        assert signals[0].payload["review_dispatched"] is False

    def test_recorded_verdict_suppresses_dispatch_entirely(self) -> None:
        # An independent merge_safe verdict at the head means the PR merges — it
        # never reaches flag_no_review, so the dispatcher is never called.
        _record_cold_review()
        ticket = own_pr(SLUG, 33).ticket
        assert ticket is not None
        rubric = Rubric.populate(ticket, ["[behaviour] A fully graded head is eligible for merge."])
        rubric.apply_grades(
            [{"ordinal": 0, "status": "pass", "rationale": "pytest tests/teatree_loop/test_pr_sweep_scanner.py"}],
            grader_identity="cold-reviewer",
            reviewed_sha=HEAD,
        )
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].kind == "pr_sweep.merged"
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_red_ci_suppresses_dispatch(self) -> None:
        # A red required check skips before the cold-review gate — no review task.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].payload["reason"] == "ci_red"

    def test_draft_suppresses_dispatch(self) -> None:
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(is_draft=True)]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].payload["reason"] == "draft"

    def test_human_approval_overlay_never_reaches_dispatch_path(self) -> None:
        # solo_overlay=False is the human-approval-required posture (a
        # collaborative overlay): the sweep never enters
        # _evaluate_solo_overlay, so no review task is enqueued. The own green
        # PR flags mergeable (notify-only) instead of arming a cold-review.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=False, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == []  # the collaborative path never auto-dispatches a review
        assert signals[0].payload["reason"] == "mergeable_awaiting_review"

    def test_external_delivery_suppresses_review_arm(self) -> None:
        # #28: the production seam — a hand-dispatched delivery agent ran
        # ``workspace ticket <ISSUE_URL>``, stamping the lease on the AUTHOR
        # ticket keyed by the ISSUE url (NOT the PR url); the ship pipeline
        # records the PR under that ticket's ``extra["prs"]``. The loop must
        # resolve the PR back to that author ticket and NOT arm a duplicate
        # review — the external reviewer is already on it. The flag-level
        # signal still fires.
        from teatree.core.models import Ticket
        from teatree.core.models.external_delivery import mark_external_delivery

        pr = _open_pr(owned=False)
        author_ticket = Ticket.objects.create(
            overlay="teatree",
            issue_url=f"https://gitlab.com/{SLUG}/-/issues/28",
            extra={"prs": {pr.url: {"draft": False}}},
        )
        mark_external_delivery(author_ticket)
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [pr]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["review_dispatched"] is False

    def test_unowned_green_pr_still_arms_review(self) -> None:
        # #28 must-still-fire: the same author-ticket-linked PR shape, but the
        # author ticket holds NO external-delivery lease (the loop owns
        # delivery). The review is still armed.
        from teatree.core.models import Ticket

        pr = _open_pr()
        Ticket.objects.create(
            overlay="teatree",
            issue_url=f"https://gitlab.com/{SLUG}/-/issues/28",
            extra={"prs": {pr.url: {"draft": False}}},
        )
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [pr]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert dispatcher.calls == [(SLUG, 33, HEAD, pr.url, "teatree")]
        assert signals[0].payload["review_dispatched"] is True

    def test_end_to_end_enqueued_task_then_recorded_verdict_merges_on_next_sweep(self) -> None:
        # Sweep 1: no verdict, armed -> flag_no_review + a real reviewing task.
        ticket = Ticket.objects.create(overlay="teatree", state=Ticket.State.SELF_REVIEWED)
        PullRequest.objects.record_opened(
            ticket=ticket, url=f"https://gitlab.com/{SLUG}/-/merge_requests/33", overlay="teatree"
        )
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=AutoReviewTaskDispatcher(),
        )

        first = scanner.scan()

        assert first[0].kind == "pr_sweep.flag_no_review"
        assert first[0].payload["review_dispatched"] is True
        assert AutoReviewDispatch.objects.filter(slug=SLUG, pr_id=33, head_sha=HEAD).count() == 1
        review_task = Task.objects.get(phase="reviewing")
        assert review_task.status == Task.Status.PENDING

        # The reviewer records a merge_safe verdict at the reviewed head.
        _record_cold_review()

        # Sweep 2 (same head): the recorded verdict authorises the merge.
        second = scanner.scan()

        assert second[0].kind == "pr_sweep.merged"
        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        # No second dispatch row — the verdict path merged instead of re-arming.
        assert AutoReviewDispatch.objects.count() == 1

    def test_dispatcher_failure_does_not_crash_sweep(self) -> None:
        @dataclass(slots=True)
        class _BoomDispatcher:
            def enqueue(self, *, slug: str, pr_id: int, head_sha: str, pr_url: str, overlay: str) -> bool:
                msg = "db down"
                raise RuntimeError(msg)

        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=_BoomDispatcher()
        )

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["review_dispatched"] is False


class TestReviewArmScopedToOwnPrs:
    """The loop review-sweep auto-arms a review ONLY for PRs the operator authored.

    ``list_open_prs`` returns every open PR in a watched repo — colleagues'
    included. Before, the solo-overlay ``flag_no_review`` path armed a
    reviewing task for ANY green+clean PR with no CLEAR, so a teammate's MR
    in a customer repo was auto-scheduled for a cold review (wasted dispatch +
    an unattended review note on their work). The arm is now gated on
    ``author_is_self``: a colleague's PR is excluded, the operator's own PR is
    still armed.
    """

    def test_colleague_pr_is_not_armed_for_review(self) -> None:
        # RED before the fix: the colleague's green+clean PR with no CLEAR flowed
        # through _evaluate_solo_overlay -> _flag_no_review -> _enqueue_review and
        # armed a reviewing task. The flag-level signal still fires (operator
        # triage), but no review is dispatched on the teammate's PR.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=COLLEAGUE_LOGIN)]})
        scanner, _ = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
            self_identities=(SELF_LOGIN,),
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["review_dispatched"] is False

    def test_own_pr_is_still_armed_for_review(self) -> None:
        # The symmetric must-still-fire: a PR authored by the operator (default
        # author=SELF_LOGIN) is armed exactly as before.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=SELF_LOGIN)]})
        scanner, _ = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
            self_identities=(SELF_LOGIN,),
        )

        signals = scanner.scan()

        assert dispatcher.calls == [(SLUG, 33, HEAD, f"https://gitlab.com/{SLUG}/-/merge_requests/33", "teatree")]
        assert signals[0].kind == "pr_sweep.flag_no_review"
        assert signals[0].payload["review_dispatched"] is True

    def test_own_pr_under_secondary_alias_is_armed(self) -> None:
        # Multi-identity: a PR authored under a secondary github login is still
        # the operator's own work and is armed (reuses the full identity set).
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author="souliane-alt")]})
        scanner, _ = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
            self_identities=(SELF_LOGIN, "souliane-alt"),
        )

        signals = scanner.scan()

        assert dispatcher.calls == [(SLUG, 33, HEAD, f"https://gitlab.com/{SLUG}/-/merge_requests/33", "teatree")]
        assert signals[0].payload["review_dispatched"] is True

    def test_unknown_author_is_not_armed(self) -> None:
        # Fail closed: a PR whose author the payload omitted is not provably ours,
        # so it is not auto-scheduled for review.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author="")]})
        scanner, _ = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
            self_identities=(SELF_LOGIN,),
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].payload["review_dispatched"] is False

    def test_colleague_pr_with_recorded_verdict_still_merges(self) -> None:
        # The author scope gates only the review-ARM, not the merge path. A
        # colleague PR with a recorded independent cold-review at head still
        # merges (the verdict is authoritative); the arm gate never runs.
        _record_cold_review()
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=COLLEAGUE_LOGIN)]})
        scanner, _ = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
            self_identities=(SELF_LOGIN,),
        )

        signals = scanner.scan()

        assert dispatcher.calls == []
        assert signals[0].kind == "pr_sweep.merged"


class TestConflictFlag:
    """Gap B: a conflicted open PR emits a flag — flag only, never an auto-rebase."""

    def test_conflicted_pr_emits_conflict_flag_without_merging(self) -> None:
        # Even fully green + cleared, a conflicted PR is flagged, not merged.
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_conflicted_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == []  # never merged
        assert api.merge_pr_calls == []  # never rebased / squash-merged
        assert notifier.calls == []
        assert notifier.flag_calls == [(SLUG, 33, "conflict", f"https://gitlab.com/{SLUG}/-/merge_requests/33")]
        assert [s.kind for s in signals] == ["pr_sweep.flag_conflict"]
        assert signals[0].payload["reason"] == "conflict"
        assert signals[0].payload["merged"] is False
        assert signals[0].payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"

    def test_conflicted_pr_that_is_behind_and_red_is_never_merge_updated(self) -> None:
        # Behind-ness is now truthful, so a conflict reaches the stale-base
        # rung's inputs. A conflict needs resolution, not a merge-update.
        _issue_clear()
        conflicted = replace(_open_pr(behind_main=True), is_conflicted=True)
        api = FakePrApiClient(prs_by_slug={SLUG: [conflicted]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert api.update_branch_calls == []
        assert [s.kind for s in signals] == ["pr_sweep.flag_conflict"]
        assert notifier.flag_calls == [(SLUG, 33, "conflict", f"https://gitlab.com/{SLUG}/-/merge_requests/33")]

    def test_conflicted_solo_overlay_pr_is_flagged_not_merged(self) -> None:
        # The conflict flag precedes the solo bypass — a conflicted PR never
        # reaches the bound-merge fallback even on a full-autonomy overlay.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_conflicted_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert signals[0].kind == "pr_sweep.flag_conflict"

    def test_non_conflicted_pr_is_not_flagged(self) -> None:
        # Anti-vacuous: a clean (non-conflicted) green+cleared PR still merges,
        # so the flag fires on the conflict, not on every PR.
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert notifier.flag_calls == []
        assert [s.kind for s in signals] == ["pr_sweep.merged"]


class TestMergeableAwaitingReviewFlag:
    """A colleague-facing own PR with no CLEAR but green+clean+up-to-date is flagged mergeable.

    On a COLLABORATIVE overlay (NOT solo_overlay) the sweep cannot auto-merge —
    a colleague review is the gate — but a silent ``no_clear_for_head`` skip
    leaves the user unaware the PR is ready. Instead the sweep DMs the user once
    per head ("mergeable, ready to request review") and never auto-requests
    review nor merges. The :class:`MergeableNotified` ledger keeps the DM at
    exactly once per head, re-firing only on a new commit.
    """

    def test_own_green_clean_uptodate_pr_with_no_clear_is_flagged_mergeable(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        assert keystone.calls == []  # never merged — no CLEAR
        assert api.merge_pr_calls == []  # never auto-merged via the bound path
        assert notifier.calls == []  # not a merge announcement
        assert notifier.flag_calls == [
            (SLUG, 33, "mergeable_awaiting_review", f"https://gitlab.com/{SLUG}/-/merge_requests/33")
        ]
        assert [s.kind for s in signals] == ["pr_sweep.flag_mergeable"]
        assert signals[0].payload["reason"] == "mergeable_awaiting_review"
        assert signals[0].payload["merged"] is False
        assert MergeableNotified.objects.filter(slug=SLUG, pr_id=33, head_sha=HEAD).count() == 1

    def test_dm_fires_once_per_head_second_sweep_is_silent(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        first = scanner.scan()
        second = scanner.scan()

        assert first[0].kind == "pr_sweep.flag_mergeable"
        # second tick on the same head: ledger already recorded -> no re-DM
        assert notifier.flag_calls == [
            (SLUG, 33, "mergeable_awaiting_review", f"https://gitlab.com/{SLUG}/-/merge_requests/33")
        ]
        assert second[0].kind == "pr_sweep.skip"
        assert second[0].payload["reason"] == "no_clear_for_head"
        assert MergeableNotified.objects.filter(slug=SLUG, pr_id=33).count() == 1

    def test_new_head_refires_the_dm(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())
        scanner.scan()

        api.prs_by_slug[SLUG] = [_open_pr(head=STALE)]
        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.flag_mergeable"
        assert notifier.flag_calls == [
            (SLUG, 33, "mergeable_awaiting_review", f"https://gitlab.com/{SLUG}/-/merge_requests/33"),
            (SLUG, 33, "mergeable_awaiting_review", f"https://gitlab.com/{SLUG}/-/merge_requests/33"),
        ]

    def test_colleague_authored_pr_is_not_flagged_mergeable(self) -> None:
        # A colleague's open PR in a watched repo is theirs — never DM it as ours.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(author=COLLEAGUE_LOGIN)]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        signals = scanner.scan()

        assert notifier.flag_calls == []
        assert signals[0].kind == "pr_sweep.skip"
        assert signals[0].payload["reason"] == "no_clear_for_head"

    def test_behind_main_pr_is_not_flagged_mergeable(self) -> None:
        # Behind-main is not "ready to request review" — not flagged.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(behind_main=True)]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        signals = scanner.scan()

        assert notifier.flag_calls == []
        assert signals[0].kind == "pr_sweep.skip"
        assert signals[0].payload["reason"] == "no_clear_for_head"

    def test_ci_red_pr_with_no_clear_is_not_flagged_mergeable(self) -> None:
        # A red PR is blocked on ci_red before the mergeable check is reached.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone())

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert notifier.flag_calls == []
        assert signals[0].kind == "pr_sweep.skip"
        assert signals[0].payload["reason"] == "ci_red"

    def test_solo_overlay_does_not_flag_mergeable(self) -> None:
        # Anti-vacuous: on a solo overlay the no-CLEAR path takes the solo
        # bypass (flag_no_review without a cold-review), never the
        # collaborative mergeable DM. The mergeable flag is the COLLABORATIVE
        # branch only.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, notifier = _scanner(api=api, keystone=FakeKeystone(), solo_overlay=True)

        signals = scanner.scan()

        assert all(reason != "mergeable_awaiting_review" for _slug, _pr, reason, _url in notifier.flag_calls)
        assert signals[0].kind == "pr_sweep.flag_no_review"


class TestSlackMergeNotifier:
    """The Slack DM notifier posts on a merge and on a flag-level signal."""

    @staticmethod
    def _backend() -> MagicMock:
        b = MagicMock()
        b.open_dm.return_value = "D-USER"
        b.post_message.return_value = {"ok": True, "ts": "1700000000.000000"}
        b.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000000"
        return b

    def test_announce_records_the_merge_once_without_dming(self) -> None:
        """A landed merge is status, not a decision — pulled, still once per SHA."""
        backend = self._backend()
        notifier = SlackMergeNotifier(backend=backend, user_id="U1")
        pr = _open_pr(pr_id=42, owned=False)
        notifier.announce(pr, merged_sha=MAIN_SHA)
        notifier.announce(pr, merged_sha=MAIN_SHA)

        backend.post_message.assert_not_called()
        rows = BotPing.objects.filter(idempotency_key=f"merge-announce:{SLUG}#42:{MAIN_SHA}")
        assert rows.count() == 1
        assert rows.first().status == BotPing.Status.PULLED
        assert rows.first().audience == "owner_delivery"
        assert rows.first().text == f"Merged <{pr.url}|{pr.title}> in teatree."

    def test_scan_records_the_merge_title_and_link_from_the_forge(self) -> None:
        _issue_clear()
        pr = replace(_open_pr(), title="Keep the release queue moving")
        scanner, _notifier = _scanner(api=FakePrApiClient(prs_by_slug={SLUG: [pr]}), keystone=FakeKeystone())
        scanner.notifier = SlackMergeNotifier(backend=self._backend(), user_id="U1")

        signals = scanner.scan()

        assert [signal.kind for signal in signals] == ["pr_sweep.merged"]
        row = BotPing.objects.get(idempotency_key=f"merge-announce:{SLUG}#{pr.number}:{MAIN_SHA}")
        assert f"<{pr.url}|{pr.title}>" in row.text

    def test_two_flag_calls_send_zero_owner_dms(self) -> None:
        backend = self._backend()
        notifier = SlackMergeNotifier(backend=backend, user_id="U1")
        notifier.flag(slug=SLUG, pr_id=42, reason="no_independent_review", url="")
        notifier.flag(slug=SLUG, pr_id=42, reason="no_independent_review", url="")

        backend.open_dm.assert_not_called()
        backend.post_message.assert_not_called()
        # The flag is INTERNAL: logged once (idempotent), never DM'd.
        rows = BotPing.objects.filter(idempotency_key=f"pr-sweep-flag:{SLUG}#42:no_independent_review")
        assert rows.count() == 1
        assert rows.first().status == BotPing.Status.LOGGED
        assert rows.first().audience == "internal"

    def test_flag_records_a_logged_row_never_a_dm(self) -> None:
        SlackMergeNotifier(backend=self._backend(), user_id="U1").flag(
            slug=SLUG, pr_id=42, reason="conflict", url="https://github.com/x/pull/42"
        )
        row = BotPing.objects.get(idempotency_key=f"pr-sweep-flag:{SLUG}#42:conflict")
        assert row.status == BotPing.Status.LOGGED
        assert "flag (conflict) <https://github.com/x/pull/42|a merge request>" in row.text

    def test_mergeable_flag_is_internal_log_only(self) -> None:
        SlackMergeNotifier(backend=self._backend(), user_id="U1").flag(
            slug=SLUG, pr_id=42, reason="mergeable_awaiting_review", url="https://github.com/x/pull/42"
        )
        row = BotPing.objects.get(idempotency_key=f"pr-sweep-flag:{SLUG}#42:mergeable_awaiting_review")
        assert row.status == BotPing.Status.LOGGED
        assert "mergeable, ready to request review <https://github.com/x/pull/42|a merge request>" in row.text


class TestErrorIsolation:
    def test_api_failure_surfaces_as_scanner_error(self) -> None:
        @dataclass(slots=True)
        class _BoomApi:
            calls: int = 0

            def list_open_prs(self, *, slug: str) -> list[PrSummary]:
                self.calls += 1
                msg = "forge broke"
                raise RuntimeError(msg)

            def merge_pr_bound(  # pragma: no cover
                self, *, slug: str, pr_id: int, expected_head_oid: str
            ) -> BoundMergeResult:
                return BoundMergeResult(merged=False)

        api = _BoomApi()
        scanner = PrSweepScanner(
            repos=(SLUG,),
            api=api,
            keystone=FakeKeystone(),
            notifier=NullMergeNotifier(),
            overlay="teatree",
        )

        with pytest.raises(ScannerError) as caught:
            scanner.scan()

        assert caught.value.error_class == ScannerErrorClass.UNKNOWN
        assert api.calls == 1

    def test_evaluate_failure_on_one_pr_does_not_prevent_sibling_from_merging(self) -> None:
        """A runtime error in _evaluate for PR A must not skip PR B."""
        clear_b = _issue_clear(pr_id=7777)
        pr_a = _open_pr(pr_id=33)
        pr_b = _open_pr(pr_id=7777)

        @dataclass(slots=True)
        class _BoomFirstKeystone:
            calls: list[int] = field(default_factory=list)

            def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
                self.calls.append(clear_id)
                if not self.calls or (self.calls == [clear_id] and len(self.calls) == 1):
                    # First call: inject a fault to simulate a merge conflict / DB error
                    msg = "simulated keystone failure"
                    raise RuntimeError(msg)
                return True, MAIN_SHA, "", "", ""  # pragma: no cover

        # Issue a CLEAR for both PRs so _evaluate reaches _merge for each.
        _issue_clear(pr_id=33)
        keystone = _BoomFirstKeystone()
        api = FakePrApiClient(prs_by_slug={SLUG: [pr_a, pr_b]})
        scanner, _ = _scanner(api=api, keystone=keystone)

        signals = scanner.scan()

        # PR A failed — its signal must be absent; PR B succeeded.
        assert len(signals) == 1
        assert signals[0].payload["pr_id"] == int(clear_b.pr_id)
        assert signals[0].kind == "pr_sweep.merged"

    def test_scanner_error_from_evaluate_propagates_out_of_scan(self) -> None:
        """A ScannerError raised inside _evaluate must not be swallowed."""
        _issue_clear()

        @dataclass(slots=True)
        class _AuthErrorKeystone:
            def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
                raise ScannerError(
                    scanner="pr_sweep",
                    error_class=ScannerErrorClass.AUTH,
                    detail="token revoked",
                )

        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(api=api, keystone=_AuthErrorKeystone())

        with pytest.raises(ScannerError):
            scanner.scan()

    def test_flag_notifier_failure_does_not_crash_sweep(self) -> None:
        """A notifier whose ``flag`` raises must not abort the conflict flag."""

        @dataclass(slots=True)
        class _BoomFlagNotifier:
            def announce(self, pr: PrSummary, *, merged_sha: str) -> None:  # pragma: no cover
                return

            def flag(self, *, slug: str, pr_id: int, reason: str, url: str, detail: str = "") -> None:
                msg = "slack down"
                raise RuntimeError(msg)

        api = FakePrApiClient(prs_by_slug={SLUG: [_conflicted_pr()]})
        scanner = PrSweepScanner(
            repos=(SLUG,),
            api=api,
            keystone=FakeKeystone(),
            notifier=_BoomFlagNotifier(),
            overlay="teatree",
        )

        signals = scanner.scan()

        assert [s.kind for s in signals] == ["pr_sweep.flag_conflict"]


class TestEvaluateOne:
    """On-demand single-PR evaluation — the event-driven sweep complement.

    ``evaluate_one`` is what a freshly recorded ``merge_safe`` verdict triggers so
    the merge does not idle a full tick cadence. It must reuse the identical
    decision ladder ``scan`` runs (no drift) and no-op cleanly when the PR is no
    longer open.
    """

    def test_evaluate_one_merges_green_cold_reviewed_solo_pr_via_the_bound_merge(self) -> None:
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        attempt = scanner.evaluate_one(slug=SLUG, pr_id=33)

        assert attempt is not None
        assert attempt.merged is True
        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert attempt.reason == "solo_overlay_no_clear"

    def test_evaluate_one_returns_none_when_pr_no_longer_open(self) -> None:
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: []})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        attempt = scanner.evaluate_one(slug=SLUG, pr_id=33)

        assert attempt is None
        assert api.merge_pr_calls == []

    def test_evaluate_one_scopes_to_the_target_pr_only(self) -> None:
        _record_cold_review(pr_id=33)
        other = _open_pr(pr_id=9999)
        api = FakePrApiClient(prs_by_slug={SLUG: [other, _open_pr(pr_id=33)]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        attempt = scanner.evaluate_one(slug=SLUG, pr_id=33)

        assert attempt is not None
        assert attempt.pr_id == 33
        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]  # 9999 (no cold review) untouched

    def test_evaluate_one_does_not_merge_without_cold_review(self) -> None:
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        attempt = scanner.evaluate_one(slug=SLUG, pr_id=33)

        assert attempt is not None
        assert attempt.merged is False
        assert attempt.decision == "flag_no_review"
        assert api.merge_pr_calls == []

    def test_evaluate_one_does_not_merge_a_contested_head(self) -> None:
        # This is the path actually took — the second reviewer's
        # merge_safe fires ``_trigger_sweep`` and the on-demand evaluation merges
        # immediately, without waiting a tick. The guard has to hold HERE, not
        # only on the periodic sweep, or the fix misses the live case.
        _record_hold(reviewer="cold-reviewer-a", at=_HOLD_AT)
        _record_cold_review(reviewer="cold-reviewer-b", at=_LATER_MERGE_SAFE_AT)
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        scanner, _ = _scanner(api=api, keystone=keystone, solo_overlay=True)

        attempt = scanner.evaluate_one(slug=SLUG, pr_id=33)

        assert attempt is not None
        assert attempt.merged is False
        assert attempt.decision == "flag_held"
        assert attempt.reason == "contested_hold_at_head"
        assert api.merge_pr_calls == []


class TestSubstrateHoldPing:
    """A HELD substrate merge pings the owner ONCE per diff (ping-and-hold, #3.1)."""

    def test_substrate_hold_pings_once_with_per_diff_key(self) -> None:
        # The anti-vacuity test (a): a substrate refusal from the keystone fires
        # exactly one notify ping with the per-diff idempotency key. Before the
        # fix the held substrate clear was swallowed silently with no ping.
        clear = _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="held: substrate change", escalation_kind="substrate")
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(api=api, keystone=keystone, substrate_pinger=pinger)

        signals = scanner.scan()

        assert signals[0].payload["decision"] == "blocked"
        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert len(pinger.calls) == 1
        text, key = pinger.calls[0]
        assert key == f"substrate-hold:{SLUG}#33:{clear.reviewed_sha}"
        assert clear.reviewed_sha in text
        assert f"<https://gitlab.com/{SLUG}/-/merge_requests/33|" in text
        assert "#33" not in text
        assert not DeferredQuestion.objects.exists()

    def test_non_substrate_block_does_not_ping(self) -> None:
        # The anti-vacuity twin (b-adjacent): a NON-substrate keystone refusal
        # never pings — the loop pings ONLY on substrate.
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="some other refusal", escalation_kind="")
        pinger = FakeSubstratePinger()
        scanner, _ = _scanner(api=api, keystone=keystone, substrate_pinger=pinger)

        scanner.scan()

        assert pinger.calls == []

    def test_substrate_hold_without_pinger_does_not_crash(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="held", escalation_kind="substrate")
        scanner, _ = _scanner(api=api, keystone=keystone, substrate_pinger=None)

        signals = scanner.scan()

        assert signals[0].payload["decision"] == "blocked"

        scanner.scan()
        assert not DeferredQuestion.objects.exists()

    def test_draft_substrate_pr_opens_no_owner_card(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(is_draft=True)]})
        keystone = FakeKeystone(merged=False, error="held", escalation_kind="substrate")
        scanner, _ = _scanner(api=api, keystone=keystone, substrate_pinger=None)

        scanner.scan()

        assert not DeferredQuestion.owner_pending().exists()

    def test_substrate_hold_sends_no_owner_dm_and_logs_once(self) -> None:
        # F3: a substrate hold is INTERNAL — logged, NEVER DM'd — so a held diff
        # can never redeliver a stale merge DM to the owner. Uses the REAL
        # NotifyWithFallbackSubstratePinger; the (unused) Slack boundary is faked
        # to prove no post is attempted across two ticks.
        clear = _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="held: substrate", escalation_kind="substrate")
        scanner, _ = _scanner(api=api, keystone=keystone, substrate_pinger=NotifyWithFallbackSubstratePinger())

        backend = MagicMock()
        backend.open_dm.return_value = "D-USER"
        backend.post_message.return_value = {"ok": True, "ts": "1700000000.000100"}

        with (
            patch("teatree.core.notify.messaging_from_overlay", return_value=backend),
            patch("teatree.core.notify.resolve_user_id", return_value="U_ME"),
        ):
            scanner.scan()
            scanner.scan()

        key = f"substrate-hold:{SLUG}#33:{clear.reviewed_sha}"
        # No owner DM at all, and the internal signal is logged exactly once.
        backend.post_message.assert_not_called()
        assert BotPing.objects.filter(idempotency_key=key, status=BotPing.Status.LOGGED).count() == 1


class TestSoloOverlaySubstrateHold:
    """Finding 2 (fail-open): the solo-overlay no-CLEAR bypass must hold substrate.

    The bypass raw-merges a green+clean+cold-reviewed own PR via
    ``merge_pr_bound`` when no CLEAR exists — with ZERO substrate gating.
    A substrate PR on a solo overlay (cold-review, no CLEAR) would therefore
    auto-merge with no hold and no ping, bypassing the keystone substrate
    guarantee. The fix classifies the PR's changed paths before the direct
    merge; a substrate diff (or an unfetchable one — fail-safe) HOLDS + pings
    instead of merging.
    """

    def test_solo_overlay_substrate_pr_holds_and_pings_no_raw_merge(self) -> None:
        # Cold-review recorded, no CLEAR, CI green — the bypass would merge — but
        # the diff touches a substrate path, so it HOLDS + pings instead.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True, substrate_pinger=pinger)

        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
            return_value=["src/teatree/core/merge/authorization.py"],
        ):
            signals = scanner.scan()

        assert api.merge_pr_calls == []  # the bound merge was NOT fired for substrate
        assert notifier.calls == []  # no merge announcement
        assert signals[0].payload["decision"] == "blocked"
        assert len(pinger.calls) == 1
        _, key = pinger.calls[0]
        assert key == f"substrate-hold:{SLUG}#33:{HEAD}"

    def test_solo_overlay_non_substrate_pr_still_merges_via_the_bound_merge(self) -> None:
        # Anti-vacuity twin: a NON-substrate diff on the solo overlay still merges
        # via the bound-merge fallback. Guards against over-gating Finding 2.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True, substrate_pinger=pinger)

        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
            return_value=["src/teatree/loop/scanners/pr_sweep.py"],
        ):
            signals = scanner.scan()

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]  # non-substrate still merges
        assert notifier.calls == [(SLUG, 33, MAIN_SHA)]
        assert pinger.calls == []
        assert signals[0].payload["reason"] == "solo_overlay_no_clear"

    def test_solo_overlay_unfetchable_paths_fail_safe_holds(self) -> None:
        # FAIL-SAFE: a real PR always changes >=1 file, so an empty changed-paths
        # list signals the forge fetch failed. The bypass must treat the can't-tell
        # case conservatively — HOLD + ping, never widen to a silent merge.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True, substrate_pinger=pinger)

        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=[]):
            signals = scanner.scan()

        assert api.merge_pr_calls == []  # the can't-tell case held, did not merge
        assert notifier.calls == []
        assert signals[0].payload["decision"] == "blocked"
        assert len(pinger.calls) == 1

    def test_solo_overlay_paths_fetch_raises_fail_safe_holds(self) -> None:
        # FAIL-SAFE: a forge exception during the changed-paths fetch must also hold,
        # never crash the sweep into the silent-merge branch.
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone()
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True, substrate_pinger=pinger)

        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
            side_effect=RuntimeError("forge down"),
        ):
            signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert notifier.calls == []
        assert signals[0].payload["decision"] == "blocked"
        assert len(pinger.calls) == 1


class TestSubstrateStandingDelegation:
    """The sweep presents the owner's config-sourced standing substrate authorizer.

    Empty (the default) presents nothing — the keystone holds substrate and the
    sweep pings-and-holds (byte-identical to before). When configured, the sweep
    re-presents the id as ``--human-authorized`` ONLY for a substrate-labeled CLEAR
    (so the interactive non-substrate refusal guard is never tripped), and posts the
    "informed, not asked" DM only when the keystone confirms the merge was
    authorized by that standing delegation.
    """

    _AUTHORIZER = "owner:standing"

    def test_no_config_presents_no_authorizer_and_holds(self) -> None:
        # Default (unset): even a substrate CLEAR is presented with an EMPTY
        # authorizer, so the keystone holds and the sweep pings-and-holds.
        clear = _issue_substrate_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=False, error="held: substrate change", escalation_kind="substrate")
        pinger = FakeSubstratePinger()
        scanner, _ = _scanner(api=api, keystone=keystone, substrate_pinger=pinger)

        signals = scanner.scan()

        assert keystone.authorized_calls == [(int(clear.pk), "")]
        assert signals[0].payload["decision"] == "blocked"
        assert api.merge_pr_calls == []
        # The hold ping fired; no auto-merge notification.
        assert len(pinger.calls) == 1
        assert pinger.calls[0][1].startswith("substrate-hold:")

    def test_config_presents_authorizer_for_substrate_clear(self) -> None:
        clear = _issue_substrate_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=True, standing_delegation_by=self._AUTHORIZER)
        pinger = FakeSubstratePinger()
        scanner, _ = _scanner(
            api=api, keystone=keystone, substrate_pinger=pinger, substrate_standing_authorizer=self._AUTHORIZER
        )

        scanner.scan()

        assert keystone.authorized_calls == [(int(clear.pk), self._AUTHORIZER)]

    def test_config_does_not_present_authorizer_for_non_substrate_clear(self) -> None:
        # A logic/docs CLEAR must NOT receive the substrate authorizer — presenting
        # ``--human-authorized`` on a non-substrate CLEAR would be refused outright.
        clear = _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=True)
        scanner, _ = _scanner(api=api, keystone=keystone, substrate_standing_authorizer=self._AUTHORIZER)

        scanner.scan()

        assert keystone.authorized_calls == [(int(clear.pk), "")]

    def test_standing_delegation_merge_posts_informed_notification(self) -> None:
        _issue_substrate_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=True, merged_sha=MAIN_SHA, standing_delegation_by=self._AUTHORIZER)
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(
            api=api, keystone=keystone, substrate_pinger=pinger, substrate_standing_authorizer=self._AUTHORIZER
        )

        signals = scanner.scan()

        assert signals[0].payload["merged"] is True
        # The ordinary merge announcement still fires...
        assert notifier.calls == [(SLUG, 33, MAIN_SHA)]
        # ...plus the "informed, not asked" substrate DM: the merge request as a link and who authorized it.
        assert len(pinger.calls) == 1
        text, key = pinger.calls[0]
        assert key == f"substrate-auto-merged:{SLUG}#33:{MAIN_SHA}"
        assert f"<https://gitlab.com/{SLUG}/-/merge_requests/33|" in text
        assert "#33" not in text
        assert self._AUTHORIZER in text

    def test_ordinary_merge_does_not_post_substrate_notification(self) -> None:
        # A non-delegated merge (keystone returns empty standing_delegation_by) posts
        # only the ordinary announcement — never the substrate auto-merge DM.
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        keystone = FakeKeystone(merged=True, standing_delegation_by="")
        pinger = FakeSubstratePinger()
        scanner, notifier = _scanner(api=api, keystone=keystone, substrate_pinger=pinger)

        scanner.scan()

        assert notifier.calls == [(SLUG, 33, MAIN_SHA)]
        assert pinger.calls == []


class TestRedSetSignalContext:
    """The sweep stamps what a CROSS-PR comparison needs onto its own signal.

    The failing REQUIRED set and the base freshness are already computed for the
    merge decision; without them on the payload the set-level report would have to
    re-list every PR and re-classify it — a second forge read and a second
    classifier, the #12 divergence this repo forbids.
    """

    def test_a_ci_red_skip_carries_its_failing_required_checks(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert signals[0].payload["reason"] == "ci_red"
        assert signals[0].payload["failing_required"] == [GITLAB_PIPELINE_CHECK_NAME]
        assert signals[0].payload["base_current"] is True
        assert signals[0].payload["url"] == f"https://gitlab.com/{SLUG}/-/merge_requests/33"

    def test_a_red_judged_against_a_moved_base_is_marked_stale(self) -> None:
        # A behind-main branch's red judged a base it has fallen behind, so
        # the report must not read it as a live verdict.
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(behind_main=True)]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone())

        with _head_pipeline("failed"):
            signals = scanner.scan()

        assert signals[0].payload["base_current"] is False
        assert signals[0].payload["failing_required"] == [GITLAB_PIPELINE_CHECK_NAME]

    def test_a_green_pr_carries_no_failing_checks(self) -> None:
        _issue_clear()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone(merged=True))

        signals = scanner.scan()

        assert signals[0].kind == "pr_sweep.merged"
        assert signals[0].payload["failing_required"] == []


class TestSoloOverlayNoClearIsNeverSilent:
    """The uncleared-PR notifier must be REACHABLE on a solo-overlay deployment.

    ``record_mergeable_notified`` has exactly one call site, inside
    ``_evaluate_no_clear_collaborative`` — a branch ``solo_overlay=True`` never enters.
    That is correct by design (a solo overlay has no colleague to route the PR to) but
    it read as live coverage, and the most recent ``MergeableNotified`` row being two
    weeks old was taken as "nothing has been stuck" rather than "the recorder cannot
    run at all". These pin the SOLO equivalents so neither can become dead code again.
    """

    def test_solo_no_clear_without_a_cold_review_still_notifies(self) -> None:
        # The solo counterpart of the mergeable DM: no CLEAR and no independent cold
        # review is flagged to the operator AND arms a reviewer — never a silent skip.
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, notifier = _scanner(
            api=api,
            keystone=FakeKeystone(),
            solo_overlay=True,
            auto_review_dispatch=True,
            dispatcher=dispatcher,
        )

        signals = scanner.scan()

        assert notifier.flag_calls == [
            (SLUG, 33, "no_independent_review", f"https://gitlab.com/{SLUG}/-/merge_requests/33")
        ]
        assert signals[0].payload["reason"] == "solo_overlay_no_review"
        assert len(dispatcher.calls) == 1
        assert MergeableNotified.objects.count() == 0  # collaborative-only ledger, never touched here

    def test_a_solo_skip_reaches_the_aged_skip_surfacer(self) -> None:
        # The other solo surface: a genuine skip (CI red) emits ``pr_sweep.skip``, which
        # the tick's ``record_sweep_outcomes`` folds into the streak ledger and announces
        # once it ages. Read end to end from the SOLO branch, not from a hand-made signal.
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr()]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone(), solo_overlay=True)
        announced: list[str] = []

        def _notify(*, text: str, idempotency_key: str) -> None:
            _ = text, idempotency_key
            announced.append(idempotency_key)

        with _head_pipeline("failed"):
            for _ in range(SURFACE_AFTER_TICKS):
                record_sweep_outcomes(scanner.scan(), notify=_notify)

        assert announced, "a solo-overlay skip must age into an announcement"


class TestUnownedOwnPrIsNeverMerged:
    """An own PR no ticket owns is refused at the sweep, never merged on a bare verdict.

    The case is a PR-keyed ticket (``workspace ticket <PR url> --adopt``) with a
    worktree on the branch, no ``PullRequest`` ledger row and no CLEAR yet. Every ticket-scoped
    merge gate resolves its ticket from the ledger, so each silently no-opped and the sweep merged
    on a hand-recorded ``merge_safe`` verdict plus green CI.
    """

    BRANCH = "5145-merge-gate-a-installed-t3-hook"

    def _pr_keyed_ticket(self, *, pr_id: int = 33) -> Ticket:
        ticket = Ticket.objects.create(
            overlay="teatree",
            issue_url=f"https://gitlab.com/{SLUG}/-/merge_requests/{pr_id}",
            state=Ticket.State.WORK_STARTED,
        )
        Worktree.objects.create(ticket=ticket, overlay="teatree", repo_path=SLUG, branch=self.BRANCH)
        return ticket

    def _sweep(self, pr: PrSummary) -> tuple[list[ScanSignal], FakePrApiClient, FakeKeystone, NullMergeNotifier]:
        api = FakePrApiClient(prs_by_slug={SLUG: [pr]})
        keystone = FakeKeystone()
        scanner, notifier = _scanner(api=api, keystone=keystone, solo_overlay=True)
        return scanner.scan(), api, keystone, notifier

    def test_unowned_own_pr_with_a_recorded_verdict_and_green_ci_is_refused(self) -> None:
        self._pr_keyed_ticket()
        _record_cold_review()

        signals, api, keystone, notifier = self._sweep(_open_pr(owned=False))

        assert api.merge_pr_calls == []
        assert keystone.calls == []
        assert [(s.kind, s.payload["reason"]) for s in signals] == [("pr_sweep.blocked", "no_owning_ticket")]
        assert notifier.flag_calls == [(SLUG, 33, "no_owning_ticket", f"https://gitlab.com/{SLUG}/-/merge_requests/33")]
        assert notifier.calls == []

    def test_unowned_own_pr_is_refused_again_on_the_next_tick(self) -> None:
        _record_cold_review()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(owned=False)]})
        scanner, _ = _scanner(api=api, keystone=FakeKeystone(), solo_overlay=True)

        scanner.scan()
        signals = scanner.scan()

        assert api.merge_pr_calls == []
        assert signals[0].payload["reason"] == "no_owning_ticket"

    def test_unowned_own_pr_without_a_cold_review_is_flagged_for_review_not_refused(self) -> None:
        dispatcher = FakeReviewDispatcher()
        api = FakePrApiClient(prs_by_slug={SLUG: [_open_pr(owned=False)]})
        scanner, notifier = _scanner(
            api=api, keystone=FakeKeystone(), solo_overlay=True, auto_review_dispatch=True, dispatcher=dispatcher
        )

        signals = scanner.scan()

        assert [s.kind for s in signals] == ["pr_sweep.flag_no_review"]
        assert [call[2] for call in notifier.flag_calls] == ["no_independent_review"]
        assert len(dispatcher.calls) == 1

    def test_owned_pr_with_a_ledger_row_still_merges(self) -> None:
        _record_cold_review()

        signals, api, _, notifier = self._sweep(_open_pr())

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert [s.payload["reason"] for s in signals] == ["solo_overlay_no_clear"]
        assert notifier.flag_calls == []

    def test_owned_pr_whose_clear_was_issued_first_still_merges_through_the_keystone(self) -> None:
        ticket = self._pr_keyed_ticket()
        MergeClear.issue(
            ClearRequest(
                pr_id=33,
                slug=SLUG,
                reviewed_sha=HEAD,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket=ticket,
            )
        )

        signals, api, keystone, notifier = self._sweep(_open_pr(owned=False))

        assert len(keystone.calls) == 1
        assert api.merge_pr_calls == []
        assert [s.kind for s in signals] == ["pr_sweep.merged"]
        assert notifier.flag_calls == []

    def test_owned_pr_whose_clear_is_for_another_head_still_resolves_its_ticket(self) -> None:
        ticket = self._pr_keyed_ticket()
        MergeClear.issue(
            ClearRequest(
                pr_id=33,
                slug=SLUG,
                reviewed_sha=STALE,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                ticket=ticket,
            )
        )
        _record_cold_review()

        signals, api, _, _ = self._sweep(_open_pr(owned=False))

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert signals[0].payload["reason"] == "solo_overlay_no_clear"

    def test_dependabot_same_repo_pr_without_a_ledger_row_still_merges(self) -> None:
        _record_cold_review(reviewer="cold-reviewer")

        signals, api, _, notifier = self._sweep(_open_pr(owned=False, author="app/dependabot", same_repo=True))

        assert api.merge_pr_calls == [(SLUG, 33, HEAD)]
        assert [s.payload["reason"] for s in signals] == ["solo_overlay_no_clear"]
        assert notifier.flag_calls == []
