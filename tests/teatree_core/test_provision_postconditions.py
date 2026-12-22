"""The aggregate provision post-condition probe."""

import tempfile
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from teatree.core.overlay import OverlayBase
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.provision.provision_postconditions import (
    aggregate_provision_post_conditions,
    evaluate_post_conditions,
)
from teatree.core.worktree.worktree_env import CACHE_DIRNAME, CACHE_FILENAME
from teatree.types import ProvisionStep
from teatree.utils import run as utils_run_mod
from teatree.utils import run_database
from tests._control_plane import enter_control_plane
from tests._overlay_hooks import bind_hooks


class _StubOverlayProvisioning(ProvisioningHooks):
    def __init__(self, overlay: "_StubOverlay") -> None:
        self._overlay = overlay

    def db_import_strategy(self, worktree):
        return self._overlay._db_strategy


class _StubOverlay(OverlayBase):
    def __init__(self, *, steps: tuple = (), db_strategy: dict | None = None) -> None:
        self._steps = list(steps)
        self._db_strategy = db_strategy
        bind_hooks(self, _StubOverlayProvisioning(self))

    def get_repos(self) -> list[str]:
        return ["repo"]

    def get_provision_steps(self, worktree):
        return self._steps


def _worktree(wt_dir: Path, *, db_name: str = "") -> SimpleNamespace:
    return SimpleNamespace(worktree_path=str(wt_dir), db_name=db_name, extra={"worktree_path": str(wt_dir)})


def _provisioned_layout(root: Path) -> tuple[Path, Path]:
    """Return ``(wt_dir, env_cache)`` for a well-formed provisioned worktree."""
    wt_dir = root / "repo"
    wt_dir.mkdir()
    cache = root / CACHE_DIRNAME / wt_dir.name / CACHE_FILENAME
    cache.parent.mkdir(parents=True)
    cache.write_text("WT_DB_NAME=x\n", encoding="utf-8")
    return wt_dir, cache


def _run(overlay: OverlayBase, worktree: SimpleNamespace) -> dict[str, bool]:
    return {p.check().name: p.check().passed for p in aggregate_provision_post_conditions(overlay, worktree)}


def test_all_core_post_conditions_hold_for_a_healthy_worktree():
    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, _cache = _provisioned_layout(Path(tmp))
        outcomes = _run(_StubOverlay(), _worktree(wt_dir))
    assert outcomes == {"worktree-dir": True, "env-cache": True}


def test_deleting_env_cache_fails_the_env_cache_post_condition():
    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, cache = _provisioned_layout(Path(tmp))
        cache.unlink()  # the falsification: env cache deleted out from under a provisioned worktree
        outcomes = _run(_StubOverlay(), _worktree(wt_dir))
    assert outcomes["worktree-dir"] is True
    assert outcomes["env-cache"] is False


def test_deleting_worktree_dir_fails_the_worktree_dir_post_condition():
    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, _cache = _provisioned_layout(Path(tmp))
        outcomes = _run(_StubOverlay(), _worktree(wt_dir / "gone"))
    assert outcomes["worktree-dir"] is False


def test_db_post_condition_included_only_when_overlay_imports_a_db():
    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, _cache = _provisioned_layout(Path(tmp))
        no_db = aggregate_provision_post_conditions(_StubOverlay(), _worktree(wt_dir, db_name="wt_db"))
        with_db = aggregate_provision_post_conditions(
            _StubOverlay(db_strategy={"kind": "dslr"}), _worktree(wt_dir, db_name="wt_db")
        )
    assert "app-db" not in {p.name for p in no_db}
    assert "app-db" in {p.name for p in with_db}


@pytest.mark.parametrize(
    ("cluster", "run_pods_hold", "probed"),
    [
        pytest.param(False, "", True, id="imported-here"),
        pytest.param(True, "17", False, id="held-by-run-pods"),
        pytest.param(True, "", True, id="no-run-database"),
    ],
)
def test_a_database_the_run_pods_hold_is_never_probed_where_provisioning_left_it(
    monkeypatch: pytest.MonkeyPatch, *, cluster: bool, run_pods_hold: str, probed: bool
) -> None:
    if cluster:
        enter_control_plane(monkeypatch)
    monkeypatch.setenv(run_database.SETTING, run_pods_hold)
    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, _cache = _provisioned_layout(Path(tmp))
        probes = aggregate_provision_post_conditions(
            _StubOverlay(db_strategy={"kind": "dump"}), _worktree(wt_dir, db_name="wt_db")
        )

    assert ("app-db" in {probe.name for probe in probes}) is probed


def test_step_post_condition_is_included_and_evaluated():
    step = ProvisionStep(name="import-db", callable=lambda: None, post_condition=lambda: False)
    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, _cache = _provisioned_layout(Path(tmp))
        outcomes = _run(_StubOverlay(steps=(step,)), _worktree(wt_dir))
    assert outcomes["step:import-db"] is False


def test_app_db_probe_fails_loud_when_psql_cannot_connect(monkeypatch):
    """A live DB is never reported "does not exist" just because the host-side probe failed.

    When ``psql -lqt`` cannot connect (fail-closed credential, container-only
    network), the ``app-db`` post-condition must fail loud with the real reason,
    not assert non-existence of a database that is demonstrably live.
    """

    def fake_run(args, *, env=None, capture_output=False, text=False, check=False, **_kwargs):
        if args and args[0] == "psql" and "-lqt" in args:
            return CompletedProcess(args, 2, "", "psql: error: connection to server failed")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with tempfile.TemporaryDirectory() as tmp:
        wt_dir, _cache = _provisioned_layout(Path(tmp))
        overlay = _StubOverlay(db_strategy={"kind": "dslr"})
        outcomes, failures = evaluate_post_conditions(overlay, _worktree(wt_dir, db_name="wt_live"))

    app_db = next(o for o in outcomes if o["name"] == "app-db")
    assert app_db["passed"] is False
    assert failures >= 1
    assert "does not exist" not in app_db["reason"]
    assert "connection" in app_db["reason"].lower()


def test_no_probes_when_worktree_has_no_on_disk_path():
    unmaterialised = SimpleNamespace(worktree_path="", db_name="", extra={})
    probes = aggregate_provision_post_conditions(_StubOverlay(), unmaterialised)
    assert probes == []
