"""A bot-authored red merge request the merge sweep skips on every real tick leaves one aged, announced streak row."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TransactionTestCase

from teatree.core.models import SweepSkipStreak
from teatree.loop.scanners.pr_sweep import PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier
from teatree.loop.scanners.pr_sweep_gitlab import ForgePrApiClient
from teatree.loop.tick import TickReport, TickRequest, run_tick
from tests._declared_repos import declaring, entry
from tests.teatree_loop.test_pr_sweep_forge_routing import (
    _GITLAB_SLUG,
    _MR_IID,
    FakeKeystone,
    RecordingArm,
    _declared_scopes,
    _gitlab_pr,
    _issue_clear,
)


class TestSweepSkipStreakThroughRealTicks(TransactionTestCase):
    def tick(self, scanner: PrSweepScanner, statusline: Path) -> TickReport:
        with (
            _declared_scopes(),
            declaring([entry("widget-api", _GITLAB_SLUG)]),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="failed"),
            patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
        ):
            return run_tick(TickRequest(scanners=[scanner]), statusline_path=statusline)

    def test_three_ticks_skipping_a_bots_red_merge_request_leave_an_aged_row_announced_once(self) -> None:
        _issue_clear()
        scanner = PrSweepScanner(
            repos=(_GITLAB_SLUG,),
            api=ForgePrApiClient(gitlab=RecordingArm(prs=[_gitlab_pr(author="acme-bot")])),
            keystone=FakeKeystone(),
            notifier=NullMergeNotifier(),
            overlay="acme",
            self_identities=("owner-login",),
        )

        with (
            TemporaryDirectory() as directory,
            patch("teatree.loop.pr_sweep_skip_surface._default_notify") as notify,
        ):
            for _ in range(3):
                report = self.tick(scanner, Path(directory) / "statusline.txt")

            assert report.errors == {}
            assert [signal.kind for signal in report.signals] == ["pr_sweep.skip"]
            row = SweepSkipStreak.objects.get(slug=_GITLAB_SLUG, pr_id=_MR_IID)
            assert (row.reason, row.tick_count) == ("ci_red", 3)
            assert row.surfaced_at is not None
        (call,) = notify.call_args_list
        assert f"<https://gitlab.com/{_GITLAB_SLUG}/-/merge_requests/{_MR_IID}|" in call.kwargs["text"]
