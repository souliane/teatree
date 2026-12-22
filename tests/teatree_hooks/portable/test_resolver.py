"""The hook manifest other repositories consume names only gates ``t3 hook run`` serves, each once."""

import shlex
from pathlib import Path

import pytest
import yaml

from teatree.hooks.portable import PORTABLE_HOOKS, UnknownHookError, run_hook

MANIFEST = Path(__file__).resolve().parents[3] / ".pre-commit-hooks.yaml"
HOOK_RUN = ["t3", "hook", "run"]


def _served_names() -> list[str]:
    entries = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    commands = [shlex.split(entry["entry"]) for entry in entries]
    assert all(command[:3] == HOOK_RUN and len(command) == len(HOOK_RUN) + 1 for command in commands), commands
    return [command[-1] for command in commands]


def test_every_manifest_entry_runs_a_portable_hook() -> None:
    assert set(_served_names()) <= set(PORTABLE_HOOKS)


def test_every_portable_hook_is_offered_once() -> None:
    assert sorted(_served_names()) == sorted(PORTABLE_HOOKS)


def test_the_manifest_ids_are_unique() -> None:
    ids = [entry["id"] for entry in yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))]

    assert len(ids) == len(set(ids))


def test_a_name_outside_the_registry_is_refused() -> None:
    with pytest.raises(UnknownHookError):
        run_hook("generate_cli_reference")
