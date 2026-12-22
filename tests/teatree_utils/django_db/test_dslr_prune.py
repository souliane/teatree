"""DSLR snapshot retention — parse, select, and the in-use / no-tool guards.

``dslr`` is an external subprocess, so it is patched; the selection arithmetic
(keep-N-newest per tenant, skip in-use tenants) runs for real.
"""

import sys
import types

import pytest
from click.testing import CliRunner
from dslr import cli as dslr_cli

from teatree.core.management.commands._workspace.helpers import prune_dslr_snapshots_skipping
from teatree.utils import run
from teatree.utils.django_db import dslr, dslr_prune
from teatree.utils.django_db.dslr_prune import parse_dslr_snapshots, prune_dslr_snapshots, stale_dslr_snapshots


def test_the_installed_snapshot_list_names_the_same_reference_in_a_narrow_terminal() -> None:
    reference = "t3test_0123456789abcdef"
    name = f"20261215_{reference}"
    show = (
        "from datetime import datetime; from types import SimpleNamespace; from dslr import cli; "
        f"cli.get_snapshots=lambda:[SimpleNamespace(name='{name}',created_at=datetime.now(),size='500 MB')]; "
        "cli.cli()"
    )
    env = {"COLUMNS": "20", "FORCE_COLOR": "1", "DATABASE_URL": "postgres://u@localhost:5432/d"}
    assert dslr.find_dslr_snapshots([sys.executable, "-c", show], env, reference, required=True) == [name]


class TestParseDslrSnapshots:
    def test_groups_names_by_tenant_newest_first(self) -> None:
        stdout = "20260101_alpha\n20260103_alpha\n20260102_beta\n\n   \n"
        parsed = parse_dslr_snapshots(stdout)
        assert parsed["alpha"] == ["20260103_alpha", "20260101_alpha"]
        assert parsed["beta"] == ["20260102_beta"]

    def test_a_token_without_a_tenant_suffix_is_ignored(self) -> None:
        assert parse_dslr_snapshots("nodateprefix\n") == {}


class TestStaleDslrSnapshots:
    def test_no_dslr_tool_selects_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # With no resolvable dslr command the pass is a safe no-op, never a guess.
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: None)
        assert stale_dslr_snapshots() == []

    def test_selects_all_but_the_kept_newest_per_tenant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        stdout = "20260101_alpha\n20260103_alpha\n20260102_alpha\n"
        monkeypatch.setattr(
            run, "run_allowed_to_fail", lambda *_a, **_k: types.SimpleNamespace(returncode=0, stdout=stdout)
        )
        assert stale_dslr_snapshots(keep=1) == ["20260102_alpha", "20260101_alpha"]

    def test_an_in_use_tenant_is_never_selected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        stdout = "20260101_alpha\n20260103_alpha\n"
        monkeypatch.setattr(
            run, "run_allowed_to_fail", lambda *_a, **_k: types.SimpleNamespace(returncode=0, stdout=stdout)
        )
        assert stale_dslr_snapshots(keep=1, in_use_tenants={"alpha"}) == []

    def test_a_failed_list_command_selects_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        monkeypatch.setattr(
            run, "run_allowed_to_fail", lambda *_a, **_k: types.SimpleNamespace(returncode=1, stdout="")
        )
        assert stale_dslr_snapshots() == []


class TestPruneDslrSnapshotsSkipping:
    def test_dry_run_with_no_tool_yields_no_labels(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: None)
        assert prune_dslr_snapshots_skipping(keep=1, in_use_tenants=set(), dry_run=True) == []

    def test_a_live_run_with_no_tool_yields_no_labels(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: None)
        assert prune_dslr_snapshots_skipping(keep=1, in_use_tenants=set(), dry_run=False) == []

    def test_dry_run_previews_the_selected_snapshots(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        stdout = "20260101_alpha\n20260103_alpha\n"
        monkeypatch.setattr(
            run, "run_allowed_to_fail", lambda *_a, **_k: types.SimpleNamespace(returncode=0, stdout=stdout)
        )
        labels = prune_dslr_snapshots_skipping(keep=1, in_use_tenants=set(), dry_run=True)
        assert any("20260101_alpha" in label for label in labels)

    def test_a_live_run_deletes_the_stale_snapshots_and_labels_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The non-dry-run path issues a delete per stale snapshot and reports it.
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        stdout = "20260101_alpha\n20260103_alpha\n"
        deletes: list[list[str]] = []

        def _record(cmd: list[str], **_k: object) -> types.SimpleNamespace:
            deletes.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout=stdout)

        monkeypatch.setattr(run, "run_allowed_to_fail", _record)
        labels = prune_dslr_snapshots_skipping(keep=1, in_use_tenants=set(), dry_run=False)
        assert labels == ["Pruned DSLR snapshot: 20260101_alpha"]
        assert ["dslr", "delete", "20260101_alpha"] in deletes

    def test_the_delete_it_issues_is_one_the_installed_dslr_accepts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        deletes: list[list[str]] = []

        def _record(cmd: list[str], **_k: object) -> types.SimpleNamespace:
            deletes.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout="20260101_alpha\n20260103_alpha\n", stderr="")

        monkeypatch.setattr(run, "run_allowed_to_fail", _record)
        prune_dslr_snapshots(keep=1)
        monkeypatch.setattr(dslr_cli, "find_snapshot", lambda name: types.SimpleNamespace(name=name))
        monkeypatch.setattr(dslr_cli, "delete_snapshot", lambda _snapshot: None)
        delete = next(cmd for cmd in deletes if "delete" in cmd)
        result = CliRunner().invoke(dslr_cli.cli, ["--url", "postgres://u:p@localhost:5432/d", *delete[1:]])
        assert result.exit_code == 0, result.output


class TestPruneDslrSnapshots:
    def test_a_refused_delete_is_not_reported_as_pruned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Reporting an undeleted snapshot makes the next run believe the disk was freed.
        monkeypatch.setattr(dslr_prune, "find_dslr_cmd", lambda *_a, **_k: ["dslr"])
        stdout = "20260101_alpha\n20260103_alpha\n"

        def _refuse_deletes(cmd: list[str], **_k: object) -> types.SimpleNamespace:
            if "delete" in cmd:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="snapshot is in use")
            return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(run, "run_allowed_to_fail", _refuse_deletes)
        assert prune_dslr_snapshots(keep=1) == []
