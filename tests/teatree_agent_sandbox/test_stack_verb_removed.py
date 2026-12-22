"""The stack verb, its package and its settings are gone, and nothing quietly brings them back."""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from django.core.management import get_commands

from teatree.agent_sandbox.t3_routes import ROUTES_FILE, load_table
from teatree.cli.django_groups_ops import OPS_GROUPS
from teatree.deploy_layout import DEPLOY_DIR
from teatree.session_guard.command_inventory import CLI_ROWS

REPO = Path(__file__).resolve().parents[2]
SWEPT_PATHS = (
    REPO / "src",
    REPO / "skills",
    REPO / DEPLOY_DIR,
    REPO / "docs",
    REPO / "tach.toml",
    *sorted(REPO.glob("*.md")),
)
REMOVED_PACKAGE = "_".join(("remote", "stack"))
REMOVED_SETTINGS_PREFIX = REMOVED_PACKAGE.upper()
REMOVED_HOST = "-".join(("factory", "test", "runner"))
REMOVED_NAMES = re.compile("|".join((REMOVED_PACKAGE, REMOVED_SETTINGS_PREFIX, REMOVED_HOST)))
IMPORT_EVERY_MODULE = """
import importlib
import pkgutil

import django

django.setup()
from teatree.instance_packages import INSTANCE_MODULES

for name in INSTANCE_MODULES:
    package = importlib.import_module(name)
    for module in pkgutil.walk_packages(package.__path__, f"{name}."):
        importlib.import_module(module.name)
"""


def _inventory_commands() -> set[str]:
    return {path.split()[0] for path in CLI_ROWS}


def _routed_verbs() -> set[str]:
    return {path.split()[1] if path.startswith("tool ") else path.split()[0] for path in load_table(ROUTES_FILE)}


def _instance_command_groups() -> set[str]:
    return set(OPS_GROUPS)


def _management_commands() -> set[str]:
    return set(get_commands())


# Each registry is paired with a sibling entry that must be present, so a registry that was never read cannot pass.
REGISTRIES: dict[str, tuple[Callable[[], set[str]], str]] = {
    "command inventory": (_inventory_commands, "box"),
    "agent-slot routes": (_routed_verbs, "box"),
    "instance command groups": (_instance_command_groups, "box"),
    "management commands": (_management_commands, "box"),
}


def test_the_stack_verb_is_absent_from_every_registry() -> None:
    names = {registry: read() for registry, (read, _) in REGISTRIES.items()}

    unread = [registry for registry, (_, kept) in REGISTRIES.items() if kept not in names[registry]]
    listing_stack = [registry for registry, found in names.items() if "stack" in found]

    assert unread == []
    assert listing_stack == []


def test_every_overlay_module_imports_in_a_fresh_interpreter_under_the_factory_settings() -> None:
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EVERY_MODULE],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"},
    )

    assert result.returncode == 0, result.stderr


def _files_naming_a_removed_name(*paths: Path) -> list[Path]:
    files = (
        file
        for path in paths
        for file in (sorted(path.rglob("*")) if path.is_dir() else [path])
        if file.is_file() and "__pycache__" not in file.parts
    )
    return [path for path in files if REMOVED_NAMES.search(path.read_text(encoding="utf-8", errors="ignore"))]


def test_the_sweep_for_removed_names_prints_a_file_that_carries_one(tmp_path: Path) -> None:
    leftover = tmp_path / "leftover.md"
    leftover.write_text(f"run it on {REMOVED_HOST}\n", encoding="utf-8")
    (tmp_path / "clean.md").write_text("nothing removed here\n", encoding="utf-8")

    assert _files_naming_a_removed_name(tmp_path) == [leftover]
    assert _files_naming_a_removed_name(leftover, tmp_path / "clean.md") == [leftover]


def test_the_sweep_reads_the_tach_configuration_and_the_overlay_docs() -> None:
    missing = [path for path in SWEPT_PATHS if not path.exists()]

    assert missing == []
    assert {REPO / "tach.toml", REPO / "docs", *REPO.glob("*.md")} <= set(SWEPT_PATHS)


def test_no_source_skill_or_deploy_file_names_the_removed_stack() -> None:
    assert _files_naming_a_removed_name(*SWEPT_PATHS) == []
