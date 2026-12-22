import sys
from unittest.mock import patch

import pytest
from gunicorn.config import Config

from teatree import admin_gunicorn
from teatree.cli.admin import _run_server


@pytest.mark.parametrize("name", ["bind", "workers", "threads", "timeout"])
def test_every_value_is_a_setting_gunicorn_accepts(name: str) -> None:
    Config().set(name, getattr(admin_gunicorn, name))


def test_the_shared_default_binds_loopback_on_the_one_port() -> None:
    assert admin_gunicorn.bind == f"127.0.0.1:{admin_gunicorn.DEFAULT_PORT}"


def test_the_port_entry_prints_the_one_port(capsys: pytest.CaptureFixture[str]) -> None:
    assert admin_gunicorn.main(["port"]) == 0
    assert capsys.readouterr().out == f"{admin_gunicorn.DEFAULT_PORT}\n"


def test_the_entry_needs_the_one_verb(capsys: pytest.CaptureFixture[str]) -> None:
    assert admin_gunicorn.main([]) == admin_gunicorn.EX_BAD_CALL
    assert "usage" in capsys.readouterr().err


def test_the_admin_command_loads_the_settings_and_binds_its_own_host() -> None:
    with patch("teatree.utils.run.run_streamed") as run_streamed:
        _run_server("127.0.0.1", admin_gunicorn.DEFAULT_PORT)

    command = run_streamed.call_args.args[0]
    assert command[:4] == [sys.executable, "-m", "gunicorn", "teatree.wsgi:application"]
    assert command[command.index("--config") + 1] == admin_gunicorn.CONFIG
    assert command[command.index("--bind") + 1] == f"127.0.0.1:{admin_gunicorn.DEFAULT_PORT}"
