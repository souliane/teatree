"""Where runs write the checkouts, provisioning runs nothing the checkout or overlay names."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.models import Worktree
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.core.runners.worktree_provision import WorktreeProvisionRunner, _setup_worktree_dir
from teatree.core.worktree.health import HealthCheck, default_health_checks
from teatree.types import DbImportStrategy, ProvisionStep
from teatree.utils import run_database
from tests._control_plane import enter_control_plane

_RUNNER = "teatree.core.runners.worktree_provision"


def _overlay(*, steps: list[object]) -> MagicMock:
    overlay = MagicMock()
    overlay.db_import_strategy.return_value = None
    overlay.get_provision_steps.return_value = steps
    overlay.post_db_steps.return_value = []
    overlay.reset_passwords_command.return_value = None
    overlay.run_commands.return_value = {}
    overlay.health_checks.return_value = []
    return overlay


def _runner(overlay: MagicMock) -> WorktreeProvisionRunner:
    worktree = MagicMock()
    worktree.db_name = ""
    return WorktreeProvisionRunner(worktree, overlay=overlay)


@pytest.mark.parametrize(
    "step",
    [
        pytest.param(ProvisionStep(name="sync", callable=lambda: None, subprocess_only=True), id="shell-out"),
        pytest.param(ProvisionStep(name="record", callable=lambda: None), id="code-that-touches-records"),
    ],
)
def test_a_step_given_as_code_is_refused_where_runs_write_the_checkouts(
    monkeypatch: pytest.MonkeyPatch, step: ProvisionStep
) -> None:
    enter_control_plane(monkeypatch)

    refusal = _runner(_overlay(steps=[step]))._checkout_work_refusal("/w/repo")

    assert refusal.startswith("provisioning /w/repo runs what the checkout names")
    assert "are Python code" in refusal


@pytest.mark.parametrize(
    ("run_pods_hold", "database", "refused_with"),
    [
        pytest.param("", {"kind": "dump"}, run_database.COMPONENT, id="no-run-database"),
        pytest.param("17", {"kind": "dump"}, "", id="held-by-run-pods"),
    ],
)
def test_a_project_database_is_refused_with_what_run_pods_lack_or_left_to_them_with_its_own_steps(
    monkeypatch: pytest.MonkeyPatch, run_pods_hold: str, database: DbImportStrategy, refused_with: str
) -> None:
    enter_control_plane(monkeypatch)
    monkeypatch.setenv(run_database.SETTING, run_pods_hold)
    overlay = _overlay(steps=[])
    overlay.db_import_strategy.return_value = database
    overlay.post_db_steps.return_value = [ProvisionStep(name="migrate", callable=lambda: None)]
    overlay.reset_passwords_command.return_value = ProvisionStep(name="reset-passwords", callable=lambda: None)
    runner = _runner(overlay)
    runner.worktree.db_name = "wt42"

    refusal = runner._checkout_work_refusal("/w/repo")

    assert (refused_with in refusal and refusal.startswith("provisioning /w/repo")) if refused_with else refusal == ""


def test_an_overlay_that_declares_no_checkout_work_provisions_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    enter_control_plane(monkeypatch)

    assert _runner(_overlay(steps=[]))._checkout_work_refusal("/w/repo") == ""


class _OverlayWithChecks(ProvisioningHooks, RuntimeHooks):
    def __init__(self, *extra_checks: HealthCheck) -> None:
        self.extra_checks = list(extra_checks)

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        return []

    def health_checks(self, worktree: Worktree) -> list[HealthCheck]:
        return [*super().health_checks(worktree), *self.extra_checks]


@pytest.mark.parametrize(
    ("extra_checks", "outcome"),
    [
        pytest.param((), "provisions", id="the-factorys-own-checks-only"),
        pytest.param((HealthCheck(name="app-answers", check=lambda: True),), "refused", id="a-check-the-overlay-adds"),
    ],
)
def test_only_the_health_checks_an_overlay_adds_count_as_its_checkout_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_checks: tuple[HealthCheck, ...], outcome: str
) -> None:
    enter_control_plane(monkeypatch)
    worktree = Worktree(db_name="", extra={"worktree_path": str(tmp_path)})
    overlay = _OverlayWithChecks(*extra_checks)

    refusal = WorktreeProvisionRunner(worktree, overlay=overlay)._checkout_work_refusal(str(tmp_path))

    assert [check.name for check in default_health_checks(overlay, worktree)] == ["worktree-exists"]
    assert ("refused" if refusal else "provisions") == outcome


def test_where_no_run_writes_the_checkouts_the_overlay_is_not_even_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = _overlay(steps=[MagicMock()])

    assert _runner(overlay)._checkout_work_refusal("/w/repo") == ""
    overlay.get_provision_steps.assert_not_called()


def test_direnv_is_never_asked_to_allow_a_checkouts_envrc_where_runs_write_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    enter_control_plane(monkeypatch)

    with patch(f"{_RUNNER}._append_envrc_lines"), patch(f"{_RUNNER}.run_step") as run_step:
        assert _setup_worktree_dir(str(tmp_path), MagicMock(), _overlay(steps=[])) is None

    run_step.assert_not_called()
