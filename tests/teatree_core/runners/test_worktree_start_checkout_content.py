"""Where runs write the checkouts, the worker starts no service, step or check the checkout or overlay names."""

from unittest.mock import MagicMock

import pytest

from teatree.core.runners.service_launch import ServiceLauncher
from teatree.core.runners.worktree_start import WorktreeStartRunner
from teatree.core.runners.worktree_verify import WorktreeVerifyRunner
from teatree.core.worktree._overlay_teardown import run_overlay_cleanup_steps
from teatree.types import ProvisionStep
from teatree.utils.git_containment.checkout_content import CheckoutContentRefusedError
from tests._control_plane import enter_control_plane


@pytest.fixture(autouse=True)
def _contained(monkeypatch: pytest.MonkeyPatch) -> None:
    enter_control_plane(monkeypatch)


def _overlay(**declared: list[object]) -> MagicMock:
    overlay = MagicMock()
    for hook, value in declared.items():
        getattr(overlay, hook).return_value = value
    return overlay


def test_starting_the_services_is_refused_before_anything_runs() -> None:
    worktree, overlay = MagicMock(unsafe=True), MagicMock()

    result = WorktreeStartRunner(worktree, overlay=overlay).run()

    assert not result.ok
    assert "runs what the checkout names" in result.detail
    worktree.assert_compose_project_unclaimed.assert_not_called()
    overlay.run_commands.assert_not_called()


def test_a_service_launch_is_refused() -> None:
    assert not ServiceLauncher(MagicMock(), "web", overlay=MagicMock()).run().ok


_STARTED: list[str] = []


def _shell_out() -> ProvisionStep:
    return ProvisionStep(name="build", callable=lambda: _STARTED.append("build"), subprocess_only=True)


def _record() -> ProvisionStep:
    return ProvisionStep(name="record", callable=lambda: _STARTED.append("record"))


@pytest.fixture(autouse=True)
def _nothing_started() -> None:
    _STARTED.clear()


def test_a_pre_run_step_given_as_code_is_refused_before_any_step_starts() -> None:
    ServiceLauncher(MagicMock(), "web", overlay=_overlay(pre_run_steps=[])).prepare()

    with pytest.raises(CheckoutContentRefusedError, match="are Python code"):
        ServiceLauncher(MagicMock(), "web", overlay=_overlay(pre_run_steps=[_record(), _shell_out()])).prepare()

    assert _STARTED == []


def test_health_checks_are_refused_only_when_the_overlay_declares_some() -> None:
    check = MagicMock()

    assert WorktreeVerifyRunner(MagicMock(), overlay=_overlay(health_checks=[])).run().ok
    assert not WorktreeVerifyRunner(MagicMock(), overlay=_overlay(health_checks=[check])).run().ok
    check.check.assert_not_called()


@pytest.mark.parametrize(
    ("shapes", "expected"),
    [
        pytest.param((), (0, []), id="none-declared"),
        pytest.param(("shell-out",), (1, []), id="code-that-shells-out"),
        pytest.param(("shell-out", "record"), (1, []), id="any-code-step-refuses-the-whole-clean-up"),
    ],
)
def test_the_overlays_clean_up_steps_run_only_where_they_may(
    shapes: tuple[str, ...], expected: tuple[int, list[str]]
) -> None:
    makers = {"shell-out": _shell_out, "record": _record}
    steps = [makers[shape]() for shape in shapes]
    step_errors: list[str] = []

    run_overlay_cleanup_steps(_overlay(cleanup_steps=steps), MagicMock(), step_errors)

    assert (len(step_errors), _STARTED) == expected
    assert all("runs what the checkout names" in error for error in step_errors)
