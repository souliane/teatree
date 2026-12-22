# test-path: cross-cutting — the contracts span the core and every instance package.
"""Conformance ledger for the import-linter contracts (transitive/laundered import boundaries).

Sibling of ``test_chokepoints.py`` / ``test_catalog.py`` / ``test_regression_rules.py``.
tach's ``depends_on`` is a direct-edge allow-list; these contracts catch the
transitive/laundered chains and the wildcard sibling-independence invariants
tach's per-module model cannot express (BLUEPRINT §17.6.2).

The green-on-tree assertion is what lets ``lint-imports`` be a trusted blocking
gate and keeps main green: a real cross-boundary import on ``src/teatree`` turns
it red. The presence assertions pin the shipped contract set so a contract cannot
be silently dropped.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from importlinter import configuration
from importlinter.application.use_cases import SUCCESS, lint_imports, read_user_options

from scripts.hooks.check_tach_modules_declared import PACKAGE_ROOT, top_level_packages, top_level_units
from teatree.instance_packages import (
    INSTANCE_DIRS,
    INSTANCE_MODULES,
    INSTANCE_PACKAGES,
    PROJECT_WIRING,
    SEAM_DEFAULT_HUB,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG = str(_REPO_ROOT / "pyproject.toml")
_CORE_FENCE = "The core imports none of the instance packages"
_ROLE_BOOT_CHECKS = "src/teatree/deploy_roles.py"
_PACKAGES_A_ROLE_STARTS = ("agent_sandbox", "forge_writer", "secret_writer", "webhook_receiver")
_LEAF_RULE = "Instance leaf modules never reach up to the seam default (no leaf -> top back-edge)"
_REACHES_THE_TOP = ("teatree.ops.management", "teatree.ops.migrations")

_EXPECTED_CONTRACTS = {
    _CORE_FENCE,
    "Substrate must not import a concrete overlay",
    "Overlays must not import private agents internals",
    "Transcript retention resolves cursor models through the app registry",
    "Review claim signal annotations stay outside runtime imports",
    "Mini-loops are mutually independent",
    "The seam default is a strict layered stack (repo table -> config -> facets -> overlay top)",
    _LEAF_RULE,
}


def _instance_units() -> set[str]:
    """Every module and package of the instance packages, dotted."""
    units: set[str] = set()
    for directory in INSTANCE_DIRS:
        for path in (_REPO_ROOT / directory).rglob("*.py"):
            parts = path.relative_to(_REPO_ROOT / "src").with_suffix("").parts
            units.add(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return units


def _within(module: str, roots: tuple[str, ...] | set[str]) -> bool:
    return any(module == root or module.startswith(f"{root}.") for root in roots)


@pytest.fixture(scope="module", autouse=True)
def _configured() -> None:
    configuration.configure()


@pytest.fixture(scope="module")
def contracts() -> tuple[dict[str, object], ...]:
    return tuple(read_user_options(config_filename=_CONFIG).contracts_options)


class TestConfig:
    def test_the_one_root_package_is_teatree(self) -> None:
        options = read_user_options(config_filename=_CONFIG)
        assert options.session_options["root_packages"] == ["teatree"]

    def test_contracts_are_non_empty(self, contracts: tuple[dict[str, object], ...]) -> None:
        assert contracts

    def test_every_contract_has_name_and_type(self, contracts: tuple[dict[str, object], ...]) -> None:
        for contract in contracts:
            assert contract.get("name"), contract
            assert contract.get("type"), contract

    def test_shipped_contract_set(self, contracts: tuple[dict[str, object], ...]) -> None:
        names = {contract["name"] for contract in contracts}
        assert names == _EXPECTED_CONTRACTS


class TestCoreFence:
    def test_every_core_top_level_unit_is_fenced(self, contracts: tuple[dict[str, object], ...]) -> None:
        fence = next(c for c in contracts if c["name"] == _CORE_FENCE)

        assert set(fence["source_modules"]) == top_level_units() - set(INSTANCE_MODULES) - set(PROJECT_WIRING)

    def test_the_instance_packages_are_the_forbidden_targets(self, contracts: tuple[dict[str, object], ...]) -> None:
        fence = next(c for c in contracts if c["name"] == _CORE_FENCE)

        assert set(fence["forbidden_modules"]) == set(INSTANCE_MODULES)

    def test_core_names_an_instance_package_only_where_it_installs_the_default(self) -> None:
        core = _REPO_ROOT / "src" / "teatree"
        instance_dirs = tuple(_REPO_ROOT / directory for directory in INSTANCE_DIRS)
        wiring = {core / f"{module.removeprefix('teatree.')}.py" for module in PROJECT_WIRING}
        naming_one = re.compile(rf"\bteatree\.(?:{'|'.join(INSTANCE_PACKAGES)})\b")
        naming = {
            (str(path.relative_to(_REPO_ROOT)), name)
            for path in core.rglob("*.py")
            if path not in wiring and not any(directory in path.parents for directory in instance_dirs)
            for name in naming_one.findall(path.read_text(encoding="utf-8"))
        }
        assert naming == {
            ("src/teatree/instance_packages.py", "teatree.seam_default"),
            ("src/teatree/config/discovery.py", "teatree.seam_default"),
            *((_ROLE_BOOT_CHECKS, f"teatree.{package}") for package in _PACKAGES_A_ROLE_STARTS),
        }

    def test_the_project_wiring_is_imported_by_no_module(self) -> None:
        wiring = "|".join(map(re.escape, PROJECT_WIRING))
        importing = re.compile(rf"^\s*(?:from|import)\s+(?:{wiring})\b", re.MULTILINE)
        sources = (_REPO_ROOT / "src").rglob("*.py")

        assert [path for path in sources if importing.search(path.read_text(encoding="utf-8"))] == []


class TestGreenOnTree:
    def test_lint_imports_passes(self) -> None:
        assert lint_imports(config_filename=_CONFIG, cache_dir=None) == SUCCESS

    def test_type_checking_edges_refuse_runtime_imports(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        shutil.copytree(_REPO_ROOT / "src", src, ignore=shutil.ignore_patterns("__pycache__"))
        edges = {
            "teatree.loops.dream.transcript_retention": ("teatree.core.models.dream_transcript_cursor",),
            "teatree.loop.review_claim_signals": (
                "teatree.core.backend_protocols",
                "teatree.scan_signal",
                "teatree.types",
            ),
        }
        for importer, targets in edges.items():
            module = (src / Path(*importer.split("."))).with_suffix(".py")
            with module.open("a", encoding="utf-8") as source:
                for target in targets:
                    source.write(f"\nimport {target}\n")
        result = subprocess.run(
            [str(Path(sys.executable).with_name("lint-imports")), "--config", _CONFIG, "--no-cache"],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(src)},
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        for importer, targets in edges.items():
            for target in targets:
                assert f"{importer} -> {target}" in result.stdout, result.stdout


class TestListsCoverTheTree:
    def test_the_leaf_rule_forbids_exactly_the_seam_default_hub(self, contracts: tuple[dict[str, object], ...]) -> None:
        leaf = next(c for c in contracts if c["name"] == _LEAF_RULE)

        assert set(leaf["forbidden_modules"]) == set(SEAM_DEFAULT_HUB)

    def test_every_instance_module_below_the_top_is_a_leaf(self, contracts: tuple[dict[str, object], ...]) -> None:
        sources = set(next(c for c in contracts if c["name"] == _LEAF_RULE)["source_modules"])
        package_markers = set(INSTANCE_MODULES) - sources

        unlisted = {
            unit
            for unit in _instance_units() - package_markers
            if not _within(unit, sources) and not _within(unit, (*SEAM_DEFAULT_HUB, *_REACHES_THE_TOP))
        }

        assert unlisted == set()
        assert not [source for source in sources if _within(source, (*SEAM_DEFAULT_HUB, *_REACHES_THE_TOP))]

    def test_every_loop_package_is_independent(self, contracts: tuple[dict[str, object], ...]) -> None:
        loops = next(c for c in contracts if c["name"] == "Mini-loops are mutually independent")
        shared_by_design = {"teatree.loops.dream", "teatree.loops.shared"}

        assert set(loops["modules"]) == top_level_packages(PACKAGE_ROOT / "loops") - shared_by_design
