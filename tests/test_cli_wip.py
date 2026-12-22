"""``t3 <overlay> wip show`` — the fixed work-scheduling posture plus the measured admission status.

Exercised through the typer ``CliRunner`` against the same ``wip`` subgroup the overlay app builder attaches via
:func:`teatree.cli.wip.register_wip_commands`, and from a process where Django is not pre-configured, the
condition of the real ``t3`` console script.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import typer
from django.test import TestCase
from pytest_django import DjangoDbBlocker
from typer.testing import CliRunner

from teatree.cli.wip import register_wip_commands
from teatree.config.control_database import URL_SETTING
from teatree.loop.phases.orchestrate import WIP
from tests._private_database_url import private_database_url

runner = CliRunner()


def _app() -> typer.Typer:
    app = typer.Typer()
    register_wip_commands(app)
    return app


class TestWipShow(TestCase):
    def test_show_prints_the_fixed_posture_then_the_admission_status(self) -> None:
        result = runner.invoke(_app(), ["wip", "show"])
        assert result.exit_code == 0
        lines = result.stdout.splitlines()
        assert lines[0] == WIP == "boost"
        assert "agent admission: measured count" in result.stdout
        assert "reserved expedited seats" in result.stdout


_UNBOOTSTRAPPED_CLI_DRIVER = """
import sys
from typer.testing import CliRunner
import typer
from teatree.cli.wip import register_wip_commands

app = typer.Typer()
register_wip_commands(app)
result = CliRunner().invoke(app, sys.argv[1:])
sys.stdout.write(result.output)
if result.exception is not None and not isinstance(result.exception, SystemExit):
    import traceback
    traceback.print_exception(type(result.exception), result.exception, result.exception.__traceback__)
raise SystemExit(result.exit_code)
"""


@pytest.mark.timeout(180)
@pytest.mark.usefixtures("django_db_setup")
class TestWipShowBootstrapsDjangoInRealProcess:
    """``wip show`` works from a process where Django is NOT pre-configured.

    The in-process :class:`~typer.testing.CliRunner` tests run inside pytest, where ``django.setup()`` has already
    configured settings, so they cannot observe the real ``t3`` console-script process, which never runs it before
    dispatching the typer overlay app. The subprocess invokes ``register_wip_commands`` directly in a process with no
    ``DJANGO_SETTINGS_MODULE`` against a private control database at head, named by its URL.
    """

    _REPO_ROOT = Path(__file__).resolve().parents[1]
    _SRC_ROOT = _REPO_ROOT / "src"

    @pytest.fixture(scope="class")
    @classmethod
    def clean_env(
        cls,
        tmp_path_factory: pytest.TempPathFactory,
        django_db_blocker: DjangoDbBlocker,
    ) -> Iterator[dict[str, str]]:
        env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
        env["XDG_DATA_HOME"] = str(tmp_path_factory.mktemp("wip-xdg"))
        env["PYTHONPATH"] = os.pathsep.join([str(cls._SRC_ROOT), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        with django_db_blocker.unblock(), private_database_url() as url:
            yield {**env, URL_SETTING: url}

    def test_show_prints_the_posture_without_improperly_configured(self, clean_env: dict[str, str]) -> None:
        shown = subprocess.run(
            [sys.executable, "-c", _UNBOOTSTRAPPED_CLI_DRIVER, "wip", "show"],
            cwd=str(self._REPO_ROOT),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        combined = shown.stdout + shown.stderr
        assert "ImproperlyConfigured" not in combined, combined
        assert shown.returncode == 0, combined
        assert shown.stdout.splitlines()[0] == WIP, combined
