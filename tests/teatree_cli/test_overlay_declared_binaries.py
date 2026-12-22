"""A factory box missing a forge CLI is a `t3 doctor` FAIL, not a push the leak gate later blocks."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

import teatree.cli.doctor.app as doctor_cli
import teatree.cli.doctor.checks_provisioning as provisioning_checks
import teatree.provisioning.probes as provisioning_probes
from teatree.cli.doctor.checks_provisioning import _check_declared_dependencies_provisioned
from teatree.provisioning.declared import declared_dependencies, project_root_for_running_code

_FORGE_CLIS = ("gh", "glab")
_DECLARED_IN = "pyproject.toml → [tool.teatree.provisioning].required_binaries"


@pytest.fixture(autouse=True)
def _only_the_overlay_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provisioning_checks, "_overlay_projects", lambda _root: {})


def _resolving_all_but(missing: str | None) -> Callable[[str], str | None]:
    return lambda name: None if name == missing else f"/usr/bin/{name}"


def _doctor_lines(home: Path, which: Callable[[str], str | None], capsys: pytest.CaptureFixture[str]) -> list[str]:
    _check_declared_dependencies_provisioned(home=home, search_dirs=[], which=which)
    return capsys.readouterr().out.splitlines()


def _naming(lines: list[str], binary: str) -> list[str]:
    return [line for line in lines if f"binary {binary!r}" in line]


def test_the_factory_pyproject_declares_both_forge_clis(tmp_path: Path) -> None:
    root = project_root_for_running_code()
    assert root is not None

    binaries = {
        dependency.name: dependency.declared_in
        for dependency in declared_dependencies(project_root=root, home=tmp_path).dependencies
        if dependency.kind == "binary"
    }

    assert {name: binaries.get(name) for name in _FORGE_CLIS} == dict.fromkeys(_FORGE_CLIS, _DECLARED_IN)


@pytest.mark.parametrize("missing", _FORGE_CLIS)
def test_a_box_without_a_forge_cli_fails_the_doctor_naming_it(
    missing: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (line,) = _naming(_doctor_lines(tmp_path, _resolving_all_but(missing), capsys), missing)

    assert line.startswith("FAIL")
    assert _DECLARED_IN in line


def test_a_box_with_both_forge_clis_reports_neither(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lines = _doctor_lines(tmp_path, lambda name: f"/usr/bin/{name}", capsys)

    assert [line for name in _FORGE_CLIS for line in _naming(lines, name)] == []


@pytest.mark.parametrize("missing", [*_FORGE_CLIS, None])
def test_doctor_command_exit_reflects_forge_cli_provisioning(
    missing: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_declarations = provisioning_checks.declared_dependencies

    def binaries_only(*, project_root: Path, home: Path, overlay_projects: dict[str, Path] | None = None):
        enumeration = original_declarations(project_root=project_root, home=home, overlay_projects=overlay_projects)
        return replace(enumeration, dependencies=[item for item in enumeration.dependencies if item.kind == "binary"])

    monkeypatch.setattr(provisioning_checks, "declared_dependencies", binaries_only)
    monkeypatch.setattr(provisioning_probes.shutil, "which", _resolving_all_but(missing))
    monkeypatch.setattr(
        doctor_cli,
        "run_doctor_checks",
        lambda **_kwargs: _check_declared_dependencies_provisioned(home=tmp_path, search_dirs=[]),
    )

    result = CliRunner().invoke(doctor_cli.doctor_app, ["check"])

    assert result.exit_code == (1 if missing else 0), result.output
    if missing is not None:
        assert f"FAIL  Declared dependency not provisioned: binary {missing!r}" in result.output
        assert _DECLARED_IN in result.output
    else:
        assert all(f"binary {name!r}" not in result.output for name in _FORGE_CLIS)
