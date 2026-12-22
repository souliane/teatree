# test-path: cross-cutting — the checks run with the control database URL (teatree.config) unset.
"""Commands that must answer without a database never connect to one in their system checks."""

import subprocess
import sys
from pathlib import Path

import pytest

from teatree.config.control_database import URL_SETTING

_REPO_ROOT = Path(__file__).resolve().parents[3]

_UNREACHABLE_DB_URL = "postgresql://nobody:nothing@127.0.0.1:1/unreachable"
_CONNECTION_REFUSED = "Connection refused"

_RUN_WITH_UNREACHABLE_DB = """
import sys
import django
django.setup()
from django.core.management import ManagementUtility
ManagementUtility(["manage.py", *sys.argv[1:]]).execute()
"""

_RUN_HOOK_WITH_UNREACHABLE_DB = """
import sys
sys.path.insert(0, "scripts/hooks")
import check_linear_migrations
sys.exit(check_linear_migrations.main())
"""


def _run(*argv: str, script: str = _RUN_WITH_UNREACHABLE_DB) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script, *argv],
        cwd=_REPO_ROOT,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(_REPO_ROOT),
            "DJANGO_SETTINGS_MODULE": "teatree.settings",
            URL_SETTING: _UNREACHABLE_DB_URL,
            "FACTORY_CLONE_DIR": str(_REPO_ROOT),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(("pr", "ensure-pr", "--repo", "{tmp}"), id="pre-push-soft-refusal"),
    ],
)
def test_runs_where_no_database_can_be_reached(argv: tuple[str, ...], tmp_path: Path) -> None:
    result = _run(*(arg.format(tmp=tmp_path) for arg in argv))

    assert _CONNECTION_REFUSED not in result.stderr
    assert result.returncode == 0, result.stderr


def test_an_ordinary_command_still_reaches_for_the_database() -> None:
    """The positive control: the URL is unreachable for real, so the commands above stay quiet by never connecting."""
    result = _run("showmigrations", "core")

    assert _CONNECTION_REFUSED in result.stderr


def test_the_migration_graph_gate_runs_where_no_database_can_be_reached() -> None:
    """CI's lint venue runs ``makemigrations --check`` with no reachable database.

    Django's own ``handle()`` degrades the consistent-history probe to a warning
    there, so the only thing that can kill the gate is its system checks naming
    every configured database.
    """
    result = _run("makemigrations", "--check", "--dry-run")

    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    assert "No changes detected" in result.stdout, result.stdout


def test_the_migration_graph_hook_runs_where_no_database_can_be_reached() -> None:
    result = _run(script=_RUN_HOOK_WITH_UNREACHABLE_DB)

    assert _CONNECTION_REFUSED not in result.stderr
    assert result.returncode == 0, result.stderr
