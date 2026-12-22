# test-path: cross-cutting — four launcher-side docker probes in four modules, one recording docker on PATH.
"""Every launcher-side probe asks docker about the one project the host launcher dispatches into."""

import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.scripts import container_visibility
from teatree.cli.doctor import checks_container_env, checks_runtime
from teatree.utils import host_os, loopback_forward
from teatree.utils.compose_project import production_compose_project

_PROJECT_LABEL = re.compile(r"label=com\.docker\.compose\.project=(\S+)")
_RECORDING_DOCKER = '#!/bin/sh\nprintf \'%s\\n\' "$*" >>"$DOCKER_CALLS"\n'

_WORKTREE_STACK = "repo-wt42"


@pytest.fixture
def docker_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``docker`` on PATH that records its argv and prints nothing, so no stack looks present."""
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    docker = shim_dir / "docker"
    docker.write_text(_RECORDING_DOCKER, encoding="utf-8")
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "docker.calls"
    log.touch()
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("DOCKER_CALLS", str(log))
    for name in ("FACTORY_COMPOSE_PROJECT", "COMPOSE_PROJECT_NAME"):
        monkeypatch.delenv(name, raising=False)
    return log


def _projects_asked(log: Path, probe: Callable[[], object]) -> set[str]:
    log.write_text("", encoding="utf-8")
    probe()
    return set(_PROJECT_LABEL.findall(log.read_text(encoding="utf-8")))


_CONTAINER_SIDE_PROBES = {
    "container_env_check": checks_container_env._running_stack_environments,
    "restart_loop_probe": checks_runtime._inspect_compose_containers,
    "admin_forwarder": loopback_forward._running_admin_containers,
}


@pytest.mark.parametrize(
    ("env", "in_container", "expected"),
    [
        pytest.param({}, False, "teatree", id="nothing_set"),
        pytest.param({"COMPOSE_PROJECT_NAME": _WORKTREE_STACK}, False, _WORKTREE_STACK, id="compose_name_only"),
        pytest.param(
            {"FACTORY_COMPOSE_PROJECT": "rolled", "COMPOSE_PROJECT_NAME": _WORKTREE_STACK},
            False,
            "rolled",
            id="rolled_project_beats_a_worktree_name",
        ),
        pytest.param(
            {"FACTORY_COMPOSE_PROJECT": "", "COMPOSE_PROJECT_NAME": _WORKTREE_STACK},
            False,
            _WORKTREE_STACK,
            id="empty_rolled_project_falls_through",
        ),
        pytest.param(
            {"FACTORY_COMPOSE_PROJECT": "rolled", "COMPOSE_PROJECT_NAME": _WORKTREE_STACK},
            True,
            "teatree",
            id="in_a_container_a_worktree_name_never_chooses",
        ),
    ],
)
def test_every_probe_asks_about_the_project_the_launcher_dispatches_into(
    docker_calls: Path, monkeypatch: pytest.MonkeyPatch, *, env: dict[str, str], in_container: bool, expected: str
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with patch.object(host_os, "running_in_a_container", return_value=in_container):
        asked = {site: _projects_asked(docker_calls, probe) for site, probe in _CONTAINER_SIDE_PROBES.items()}
        if not in_container:
            asked["hook_cli_pick"] = _projects_asked(docker_calls, container_visibility.cli_pick)
        resolved = production_compose_project()

    assert resolved == expected
    assert asked == {site: {expected} for site in asked}
    assert ("hook_cli_pick" in asked) is (not in_container)
