"""``t3 <overlay> review record`` triggers the pr_sweep merge on demand.

The case: a ``merge_safe`` :class:`ReviewVerdict` was recorded
for an own PR the periodic sweep was waiting on, but nothing re-ran the sweep —
so the autonomous merge idled a full tick cadence. The fix makes ``review record`` run the sweep's
single-PR decision the moment a ``merge_safe`` verdict lands, so the merge does
not depend on the next periodic tick.

Integration-style: the real ``review record`` management command and real ORM
rows; only the sweep-scanner builder (which would otherwise reach the forge over
``gh``) is stubbed with a fake whose single-PR evaluation is asserted.
"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import StringIO
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.loop.scanners.pr_sweep import MergeAttempt, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier
from tests._declared_repos import declaring, entry
from tests.teatree_core.conftest import seed_merge_safe_verdict
from tests.teatree_loop.test_pr_sweep_scanner import FakeKeystone, FakePrApiClient, _open_pr

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_SLUG = "souliane/teatree"
_PR_ID = 2014
_HEAD = "497d468df76022b280caffceb400739d5ced9baa"
_SWEEP_MOD = "teatree.loop.sweep_on_demand"


@dataclass(slots=True)
class _FakeSweepScanner:
    """Stand-in for the per-overlay ``PrSweepScanner`` the trigger builds."""

    merged: bool = True
    waiting: bool = False
    calls: list[tuple[str, int]] = field(default_factory=list)

    def evaluate_one(self, *, slug: str, pr_id: int) -> MergeAttempt:
        self.calls.append((slug, pr_id))
        return MergeAttempt(
            slug=slug,
            pr_id=pr_id,
            decision="waiting_on_critic" if self.waiting else ("merged" if self.merged else "flag_no_review"),
            merged=self.merged,
            merged_sha="b" * 40 if self.merged else "",
            reason="solo_overlay_no_clear" if self.merged else "solo_overlay_no_review",
        )


def _record(*, verdict: str = "merge_safe", stdout: StringIO | None = None) -> dict[str, object]:
    return cast(
        "dict[str, object]",
        call_command(
            "review",
            "record",
            str(_PR_ID),
            _SLUG,
            reviewed_sha=_HEAD,
            verdict=verdict,
            reviewer_identity="cold-reviewer-agent",
            gh_verify_result="green",
            blast_class="logic",
            stderr=stdout,
        ),
    )


class TestRecordTriggersSweep(TestCase):
    def test_live_critic_prints_waiting_instead_of_blocked(self) -> None:
        scanner = _FakeSweepScanner(merged=False, waiting=True)
        output = StringIO()
        with patch(f"{_SWEEP_MOD}._sweep_scanner_for_overlay", return_value=scanner):
            result = _record(stdout=output)

        assert result["recorded"] is True
        assert f"pr_sweep waiting on {_SLUG}#{_PR_ID}" in output.getvalue()
        assert "pr_sweep blocked" not in output.getvalue()

    def test_merge_safe_verdict_triggers_an_on_demand_sweep_merge(self) -> None:
        scanner = _FakeSweepScanner(merged=True)
        with patch(f"{_SWEEP_MOD}._sweep_scanner_for_overlay", return_value=scanner):
            result = _record()

        assert result["recorded"] is True
        assert scanner.calls == [(_SLUG, _PR_ID)]

    def test_hold_verdict_does_not_trigger_a_sweep_merge(self) -> None:
        scanner = _FakeSweepScanner(merged=True)
        with patch(f"{_SWEEP_MOD}._sweep_scanner_for_overlay", return_value=scanner):
            result = _record(verdict="hold")

        assert result["recorded"] is True
        assert scanner.calls == []

    def test_sweep_trigger_failure_does_not_break_verdict_recording(self) -> None:
        with patch(f"{_SWEEP_MOD}._sweep_scanner_for_overlay", side_effect=RuntimeError("forge down")):
            result = _record()

        assert result["recorded"] is True


@contextmanager
def _ambient_reads() -> Generator[None]:
    with (
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=["src/teatree/x.py"]),
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green"),
        patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
        declaring([entry("teatree", _SLUG)]),
    ):
        yield


class TestRecordReportsTheSweepsRefusal(TestCase):
    """The same ``review record`` -> on-demand sweep seam, with a REAL scanner and only the forge faked."""

    def _record_with_real_sweep(self, *, owned: bool) -> tuple[FakePrApiClient, str]:
        api = FakePrApiClient(prs_by_slug={_SLUG: [_open_pr(pr_id=_PR_ID, head=_HEAD, owned=owned)]})
        scanner = PrSweepScanner(
            repos=(_SLUG,),
            api=api,
            keystone=FakeKeystone(),
            notifier=NullMergeNotifier(),
            overlay="teatree",
            solo_overlay=True,
            self_identities=("souliane",),
        )
        out = StringIO()
        with _ambient_reads(), patch(f"{_SWEEP_MOD}._sweep_scanner_for_overlay", return_value=scanner):
            call_command(
                "review",
                "record",
                str(_PR_ID),
                _SLUG,
                reviewed_sha=_HEAD,
                verdict="merge_safe",
                reviewer_identity="cold-reviewer-agent",
                gh_verify_result="green",
                blast_class="logic",
                stdout=out,
                stderr=out,
            )
        return api, out.getvalue()

    def test_an_unowned_own_pr_prints_the_refusal_and_never_merges(self) -> None:
        api, printed = self._record_with_real_sweep(owned=False)

        assert api.merge_pr_calls == []
        assert f"pr_sweep blocked {_SLUG}#{_PR_ID}: no_owning_ticket" in printed

    def test_an_owned_pr_the_factorys_own_review_covers_prints_the_merged_line(self) -> None:
        seed_merge_safe_verdict(slug=_SLUG, pr_id=_PR_ID, sha=_HEAD)

        api, printed = self._record_with_real_sweep(owned=True)

        assert api.merge_pr_calls == [(_SLUG, _PR_ID, _HEAD)]
        assert f"pr_sweep merged {_SLUG}#{_PR_ID}" in printed
