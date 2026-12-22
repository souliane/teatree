"""No hook, session or laptop command starts a factory worker or its loops: they run only in Kubernetes pods."""

import json
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
HOOK_MANIFESTS = (_REPO / "hooks" / "factory-hooks.json",)
WORKER_STARTERS = (
    _REPO / "hooks" / "scripts" / "worker_supervisor.py",
    _REPO / "src" / "teatree" / "utils" / "worker_spawn.py",
    _REPO / "src" / "teatree" / "cli" / "loop" / "reactive_start.py",
)


def registered_commands(node: object) -> list[str]:
    if isinstance(node, dict):
        own = [node["command"]] if isinstance(node.get("command"), str) else []
        return own + [command for value in node.values() for command in registered_commands(value)]
    if isinstance(node, list):
        return [command for value in node for command in registered_commands(value)]
    return []


@pytest.mark.parametrize("manifest", HOOK_MANIFESTS, ids=lambda path: path.name)
def test_no_registered_hook_supervises_a_worker(manifest: Path) -> None:
    commands = registered_commands(json.loads(manifest.read_text(encoding="utf-8")))

    assert commands
    assert [command for command in commands if "worker" in command] == []


@pytest.mark.parametrize("starter", WORKER_STARTERS, ids=lambda path: path.name)
def test_the_local_worker_starters_are_gone(starter: Path) -> None:
    assert not starter.exists()


def test_a_planted_worker_hook_would_be_found() -> None:
    planted = {"hooks": {"SessionStart": [{"hooks": [{"command": "${ROOT}/hooks/scripts/worker_supervisor.py"}]}]}}

    assert registered_commands(planted) == ["${ROOT}/hooks/scripts/worker_supervisor.py"]
