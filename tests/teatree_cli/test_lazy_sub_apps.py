"""``t3 doctor``, ``setup``, ``loop`` and ``notion`` load their module trees when reached, with the same surface."""

import subprocess
import sys
from importlib import import_module
from pathlib import Path

import click
import pytest
from typer.main import get_command, get_group

import teatree.cli as tc

REPO_ROOT = Path(__file__).resolve().parents[2]
_LAZY = {
    "doctor": ("teatree.cli.doctor", "doctor_app"),
    "setup": ("teatree.cli.setup", "setup_app"),
    "loop": ("teatree.cli.loop", "loop_app"),
    "notion": ("teatree.cli.notion", "notion_app"),
}


def test_importing_the_cli_loads_none_of_the_lazy_sub_apps() -> None:
    modules = sorted(module for module, _ in _LAZY.values())
    probe = f"import sys; import teatree.cli; print([m for m in {modules!r} if m in sys.modules])"
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=600, check=True, cwd=REPO_ROOT
    )
    assert result.stdout.strip() == "[]"


@pytest.mark.parametrize("name", sorted(_LAZY))
def test_the_stand_in_answers_with_the_real_apps_commands_options_and_help(name: str) -> None:
    root = get_command(tc.app)
    lazy = root.get_command(click.Context(root), name)
    module, attribute = _LAZY[name]
    real = get_group(getattr(import_module(module), attribute))

    assert (
        sorted(lazy.list_commands(click.Context(lazy))),
        [param.name for param in lazy.params],
        lazy.get_short_help_str(limit=200),
    ) == (
        sorted(real.list_commands(click.Context(real))),
        [param.name for param in real.params],
        real.get_short_help_str(limit=200),
    )
