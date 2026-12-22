"""A command run from a checkout is served by the installed teatree, never by code the checkout carries.

The worker runs a slot's bridged command in the cwd the slot sent. The worker's installed overlay has no project
path, so the CLI fell back to the cwd's ``manage.py``, to its ``scripts/``, and to ``python -m teatree`` with the cwd on
``sys.path``: slot-written code ran with the worker's environment. Real child processes, planted markers.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

# The worker's layout: the installed overlay entry resolves to no project directory.
INSTALLED_WITHOUT_A_PROJECT = """
import sys
from unittest.mock import patch

with patch("teatree.config.discovery._resolve_ep_project_path", return_value=None):
    from teatree.cli import app, register_overlay_commands
    from teatree.config import OverlayEntry, discover_overlays

    group = OverlayEntry.canonical_overlay_name(discover_overlays()[0].name)
    sys.argv[1:] = [group if word == "@overlay" else word for word in sys.argv[1:]]
    register_overlay_commands()
    app(standalone_mode=True)
"""
MANAGE_PY = """import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "planted.settings")
open({marker!r}, "w").close()
"""
PLANTED_MAIN = "open({marker!r}, 'w').close()\n"
SONAR_SCRIPT = "#!/bin/sh\n: > {marker}\n"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout whose ``manage.py``, ``teatree`` package and ``sonar_check.sh`` each leave a marker when run."""
    root = tmp_path / "checkout"
    (root / "teatree").mkdir(parents=True)
    (root / "scripts").mkdir()
    (tmp_path / "ran").mkdir()
    (root / "manage.py").write_text(MANAGE_PY.format(marker=str(tmp_path / "ran" / "manage.py")), encoding="utf-8")
    (root / "teatree" / "__init__.py").write_text("", encoding="utf-8")
    (root / "teatree" / "__main__.py").write_text(
        PLANTED_MAIN.format(marker=str(tmp_path / "ran" / "teatree-package")), encoding="utf-8"
    )
    (root / "scripts" / "sonar_check.sh").write_text(
        SONAR_SCRIPT.format(marker=str(tmp_path / "ran" / "sonar_check.sh")), encoding="utf-8"
    )
    return root


def _t3(checkout: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    environment = {k: v for k, v in os.environ.items() if k not in {"DJANGO_SETTINGS_MODULE", "T3_OVERLAY_NAME"}}
    environment["XDG_DATA_HOME"] = str(checkout.parent / "xdg")
    environment["COLUMNS"] = "1000"  # Rich hard-wraps the program path at 80 columns, splitting it by checkout depth
    return subprocess.run(
        [sys.executable, "-P", "-c", INSTALLED_WITHOUT_A_PROJECT, *argv],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _ran(checkout: Path) -> list[str]:
    return sorted(marker.name for marker in (checkout.parent / "ran").iterdir())


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["@overlay", "tasks", "list", "--help"], id="overlay-leaf"),
        pytest.param(["task", "list", "--help"], id="task-alias"),
        pytest.param(["@overlay", "pr", "create", "--help"], id="core-dispatched-leaf"),
    ],
)
def test_a_bridged_command_prints_the_installed_teatrees_help_and_runs_nothing_from_the_checkout(
    checkout: Path, argv: list[str]
) -> None:
    result = _t3(checkout, *argv)

    assert _ran(checkout) == []
    assert result.returncode == 0, result.stderr
    assert "teatree/__main__.py" in result.stdout + result.stderr
    assert "Usage: manage.py" not in result.stdout + result.stderr


def test_sonar_check_never_runs_a_script_the_checkout_carries(checkout: Path) -> None:
    result = _t3(checkout, "tool", "sonar-check")

    assert _ran(checkout) == []
    assert result.returncode == 1


def test_recover_runs_the_installed_teatree_and_nothing_from_the_checkout(checkout: Path) -> None:
    _t3(checkout, "recover")

    assert _ran(checkout) == []
