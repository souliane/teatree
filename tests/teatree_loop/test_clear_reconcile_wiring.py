"""The CLEAR reconciler is wired into the loop, not merely defined.

Reclassifying a merged PR out of the doctor FAIL only moves a permanent finding one
severity down — the row still stands unconsumed and every backlog surface still names
it. Convergence needs the reconciler to RUN unattended, so an unwired reconciler leaves
the ticket's actual complaint (73 unconsumed authorisations, nothing reporting them)
exactly where it was. Same for the self-improve detector's forge reader: its default is
the fail-safe ``unverified_reader``, so a detector nobody arms reports nothing at all.

The intake-budget adapter is pinned here too: it moved modules in this change and
had no test of its own, so nothing would have caught the move dropping its call.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlays.metadata import MetadataHooks
from teatree.loop.reconcile_lanes import reconcile_holder_pr_rows_best_effort
from teatree.loop.scanner_factories import _pr_sweep_scanner_for
from teatree.loop.self_improve.detectors import ForgottenMergeDetector
from teatree.loop.self_improve.schedule import _cheap_detectors
from tests._git_repo import make_git_repo, run_git
from tests._overlay_answer import answer_overlays

_RECONCILE = "teatree.core.merge.clear_reconcile.reconcile_settled_clears"
_HOLDER_RECONCILE = "teatree.core.intake.budget.reconcile_holder_pr_rows"


def _backend(name: str = "t3-teatree") -> OverlayBackends:
    config = MagicMock(spec=OverlayConfig)
    config.get_github_token = lambda: ""
    metadata = MagicMock(spec=MetadataHooks)
    metadata.get_followup_repos = lambda: ["acme/repo"]
    overlay = MagicMock(spec=OverlayBase)
    overlay.config = config
    overlay.get_followup_repos = metadata.get_followup_repos
    return OverlayBackends(
        name=name,
        hosts=(MagicMock(spec=CodeHostBackend),),
        messaging=None,
        ready_labels=(),
        overlay=overlay,
        identities=(),
    )


class TestSweepLaneWiring(TestCase):
    @pytest.fixture(autouse=True)
    def _muzzle_entry_points(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer_overlays(monkeypatch)

    def test_the_sweep_lane_reconciles_settled_clears(self) -> None:
        with patch(_RECONCILE) as reconcile:
            assert _pr_sweep_scanner_for(_backend(), slack_user_id="") is not None

        assert reconcile.call_count == 1
        assert reconcile.call_args.kwargs["read_state"] is not None

    def test_a_failing_reconcile_never_stops_the_sweep_being_built(self) -> None:
        with patch(_RECONCILE, side_effect=RuntimeError("forge down")):
            assert _pr_sweep_scanner_for(_backend(), slack_user_id="") is not None


class TestSweepHeadCarryWiring(TestCase):
    @pytest.fixture(autouse=True)
    def _muzzle_entry_points(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer_overlays(monkeypatch)

    @pytest.fixture(autouse=True)
    def _scratch(self, tmp_path: Path) -> None:
        self.scratch = tmp_path

    def _merge_request_with_a_merge_of_main(self) -> tuple[Path, str, str]:
        origin = make_git_repo(self.scratch / "origin")
        (origin / "b.txt").write_text("base\n")
        run_git(origin, "add", "-A")
        run_git(origin, "commit", "-q", "-m", "base")
        run_git(origin, "checkout", "-q", "-b", "mr")
        (origin / "mr.txt").write_text("mr\n")
        run_git(origin, "add", "-A")
        run_git(origin, "commit", "-q", "-m", "mr change")
        old = run_git(origin, "rev-parse", "HEAD")
        clone = self.scratch / "clone"
        run_git(self.scratch, "clone", "-q", str(origin), str(clone))
        run_git(origin, "checkout", "-q", "main")
        (origin / "b.txt").write_text("main edit\n")
        run_git(origin, "add", "-A")
        run_git(origin, "commit", "-q", "-m", "main moves")
        run_git(origin, "checkout", "-q", "mr")
        run_git(origin, "merge", "-q", "--no-edit", "main")
        return clone, old, run_git(origin, "rev-parse", "HEAD")

    def test_the_production_sweep_reads_the_head_lineage_of_a_merge_or_pull_request(self) -> None:
        clone, old, new = self._merge_request_with_a_merge_of_main()
        rows = (
            ("gitlab", "gitlab_api_for", {"target_branch": "main", "sha": new}),
            ("github", "github_replay_reads", {"base": {"ref": "main"}, "head": {"sha": new}}),
        )
        for host_kind, reads, answer in rows:
            with self.subTest(host_kind=host_kind):
                request = MagicMock()
                request.get_json.return_value = answer
                with (
                    patch(_RECONCILE),
                    patch("teatree.loop.scanners.head_lineage.matching_clone", return_value=clone),
                    patch(f"teatree.loop.scanners.head_lineage.{reads}", return_value=request),
                ):
                    scanner = _pr_sweep_scanner_for(_backend(), slack_user_id="")

                    assert scanner is not None
                    assert scanner.head_lineage is not None
                    lineage = scanner.head_lineage(
                        slug="example/repo", pr_id=7, host_kind=host_kind, old_head=old, new_head=new
                    )

                assert lineage is not None
                assert lineage.identical
                assert lineage.refusal_reason == ""


class TestHolderReconcileSurvivedTheMove(TestCase):
    """The intake reconcile still runs — it moved modules in this change, untested."""

    @pytest.fixture(autouse=True)
    def _muzzle_entry_points(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer_overlays(monkeypatch)

    def test_the_adapter_still_reaches_the_budget_reconcile(self) -> None:
        with patch(_HOLDER_RECONCILE) as reconcile:
            reconcile_holder_pr_rows_best_effort("t3-teatree")

        assert reconcile.call_args.args == ("t3-teatree",)
        assert reconcile.call_args.kwargs["read_state"] is not None

    def test_a_failing_reconcile_never_propagates(self) -> None:
        with patch(_HOLDER_RECONCILE, side_effect=RuntimeError("forge down")):
            reconcile_holder_pr_rows_best_effort("t3-teatree")


class TestDetectorReaderWiring(TestCase):
    def test_the_cheap_tier_arms_the_forgotten_merge_reader(self) -> None:
        detector = next(d for d in _cheap_detectors() if isinstance(d, ForgottenMergeDetector))

        assert detector.read_state is not ForgottenMergeDetector().read_state
        assert detector.read_state.__name__ == "pr_open_state"
