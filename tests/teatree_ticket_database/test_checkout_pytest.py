"""The env_files override follows the pytest config pytest itself reads, and is spelled in one module."""

import ast
from pathlib import Path

import pytest

from teatree.ticket_database import checkout_pytest
from teatree.ticket_database.checkout_pytest import ENV_FILES_OVERRIDE, pytest_config

SRC = Path(__file__).resolve().parents[2] / "src"
DECLARES = "[pytest]\nenv_files =\n    .env.test\n"


@pytest.mark.parametrize(
    ("files", "overridden"),
    [
        ({"pytest.ini": DECLARES}, True),
        ({"pytest.ini": "[pytest]\naddopts = -q\n", "tox.ini": DECLARES}, False),
        ({"pytest.ini": "", "setup.cfg": "[tool:pytest]\nenv_files = .env\n"}, False),
        ({"pyproject.toml": '[tool.pytest.ini_options]\nenv_files = [".env"]\n'}, True),
        ({"pyproject.toml": "[tool.ruff]\nline-length = 1\n", "tox.ini": DECLARES}, True),
        ({"setup.cfg": "[tool:pytest]\nenv_files = .env\n"}, True),
        ({"setup.cfg": "[flake8]\nenv_files = .env\n"}, False),
        ({"pytest.ini": "[pytest]\n# env_files = .env\n"}, False),
        ({}, False),
    ],
)
def test_the_override_is_given_only_when_the_config_pytest_reads_declares_env_files(
    tmp_path: Path, files: dict[str, str], *, overridden: bool
) -> None:
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    flags, _ = pytest_config(tmp_path, tmp_path, {})
    assert (flags[-2:] == list(ENV_FILES_OVERRIDE)) is overridden


def test_a_broken_config_is_refused_before_any_database_work(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("not toml [", encoding="utf-8")
    with pytest.raises(ValueError, match="pytest options"):
        pytest_config(tmp_path, tmp_path, {})


def test_no_module_but_the_home_spells_the_override() -> None:
    home = Path(checkout_pytest.__file__).resolve()
    spelled = [
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in sorted(SRC.rglob("*.py"))
        if path.resolve() != home
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("env_files=")
    ]

    assert spelled == []


def test_the_slot_database_options_have_one_home_in_the_checkout_command() -> None:
    home = Path(checkout_pytest.__file__).resolve()
    for flag in ("--reuse-db", "--create-db"):
        sites = [
            path
            for package in ("agent_sandbox", "ticket_database")
            for path in (SRC / "teatree" / package).rglob("*.py")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Constant) and node.value == flag
        ]
        assert sites == [home], sites


def test_the_installed_snapshot_command_setting_has_one_home() -> None:
    sites = [
        path.relative_to(SRC / "teatree")
        for path in (SRC / "teatree").rglob("*.py")
        if '"DSLR_CMD"' in path.read_text(encoding="utf-8")
    ]
    assert sites == [Path("utils/django_db/dslr.py")]
