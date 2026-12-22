import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from teatree.instance_packages import INSTANCE_MODULES
from tests._ci_workflows import REPO_ROOT

CYCLE = "Circular dependency detected"


def tach_check(project: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tach", "check"],
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=120,
    )


def two_module_project(project: Path, *, a_imports_b: bool, b_imports_a: bool, a_deps: str, b_deps: str) -> None:
    for name, imports in (
        ("pkg_a", "import pkg_b" if a_imports_b else ""),
        ("pkg_b", "import pkg_a" if b_imports_a else ""),
    ):
        (project / "src" / name).mkdir(parents=True)
        (project / "src" / name / "__init__.py").write_text(imports + "\n", encoding="utf-8")
    (project / "tach.toml").write_text(
        'source_roots = ["src"]\nforbid_circular_dependencies = true\nignore_type_checking_imports = true\n'
        f'interfaces = []\n\n[[modules]]\npath = "pkg_a"\ndepends_on = {a_deps}\n\n'
        f'[[modules]]\npath = "pkg_b"\ndepends_on = {b_deps}\n',
        encoding="utf-8",
    )


def unlisted_modules_of(package: Path, dotted: str, listed: set[str]) -> set[str]:
    unlisted: set[str] = set()
    if not (package / "__init__.py").is_file() or dotted in listed:
        return unlisted
    for entry in package.iterdir():
        is_module = entry.suffix == ".py" and entry.stem != "__init__"
        is_subpackage = (entry / "__init__.py").is_file() and entry.name != "migrations"
        if (is_module or is_subpackage) and f"{dotted}.{entry.stem}" not in listed:
            unlisted.add(f"{dotted}.{entry.stem}")
    return unlisted


def unlisted_top_level_modules(src_root: Path, listed: set[str]) -> set[str]:
    return set().union(*(unlisted_modules_of(package, package.name, listed) for package in src_root.iterdir()))


class TestTachBoundaries:
    def test_every_top_level_module_of_the_live_tree_is_listed_in_the_live_config(self) -> None:
        config = tomllib.loads((REPO_ROOT / "tach.toml").read_text(encoding="utf-8"))
        listed = {module["path"] for module in config["modules"]}
        src = REPO_ROOT / "src"
        instance = {module: src / "teatree" / module.removeprefix("teatree.") for module in INSTANCE_MODULES}
        assert set().union(*(unlisted_modules_of(path, dotted, listed) for dotted, path in instance.items())) == set()

    def test_a_top_level_module_missing_from_the_config_is_reported(self, tmp_path: Path) -> None:
        package = tmp_path / "pkg"
        (package / "subpackage").mkdir(parents=True)
        (package / "migrations").mkdir()
        (package / "static").mkdir()
        for module in ("__init__", "listed", "unlisted", "subpackage/__init__", "migrations/__init__"):
            (package / f"{module}.py").write_text("", encoding="utf-8")
        assert unlisted_top_level_modules(tmp_path, {"pkg.listed"}) == {"pkg.unlisted", "pkg.subpackage"}

    def test_a_listed_package_covers_its_own_top_level_modules(self, tmp_path: Path) -> None:
        (tmp_path / "pkg").mkdir()
        for module in ("__init__", "inside"):
            (tmp_path / "pkg" / f"{module}.py").write_text("", encoding="utf-8")
        assert unlisted_top_level_modules(tmp_path, {"pkg"}) == set()

    def test_an_import_cycle_fails_and_is_named(self, tmp_path: Path) -> None:
        two_module_project(tmp_path, a_imports_b=True, b_imports_a=True, a_deps='["pkg_b"]', b_deps='["pkg_a"]')
        result = tach_check(tmp_path)
        assert result.returncode != 0
        assert CYCLE in result.stdout

    def test_the_live_factory_tree_passes(self) -> None:
        result = tach_check(REPO_ROOT)
        assert result.returncode == 0, result.stdout

    @pytest.mark.parametrize("type_only", [False, True], ids=["runtime", "type-only"])
    def test_a_new_import_between_unrelated_live_modules_fails_the_live_config(
        self, tmp_path: Path, *, type_only: bool
    ) -> None:
        config = tomllib.loads((REPO_ROOT / "tach.toml").read_text(encoding="utf-8"))
        leaves = [
            module["path"]
            for module in config["modules"]
            if not module["depends_on"]
            and (REPO_ROOT / "src" / Path(*module["path"].split("."))).with_suffix(".py").is_file()
        ]
        importer, imported = leaves[0], leaves[1]
        shutil.copy(REPO_ROOT / "tach.toml", tmp_path)
        shutil.copytree(REPO_ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
        importer_file = (tmp_path / "src" / Path(*importer.split("."))).with_suffix(".py")
        import_code = f"import {imported}"
        if type_only:
            import_code = f"from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    {import_code}"
        with importer_file.open("a", encoding="utf-8") as source:
            source.write(f"\n\n{import_code}\n")
        result = tach_check(tmp_path)
        assert result.returncode != 0
        assert f"Module '{importer}' cannot depend on '{imported}'" in result.stdout

    def test_the_live_config_governs_every_instance_package_and_forbids_cycles(self) -> None:
        config = tomllib.loads((REPO_ROOT / "tach.toml").read_text(encoding="utf-8"))
        paths = {module["path"] for module in config["modules"]}
        assert config["forbid_circular_dependencies"] is True
        assert "src" in config["source_roots"]
        assert set(INSTANCE_MODULES) <= paths


class TestTachIsAHookAndALane:
    def test_the_pre_commit_config_carries_a_hook_with_id_tach(self) -> None:
        config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
        hooks = {hook["id"]: hook for repo in config["repos"] for hook in repo["hooks"]}
        assert hooks["tach"]["entry"] == "uv run tach check"
        assert hooks["tach"]["always_run"] is True

    def test_the_pre_commit_config_refuses_an_undeclared_top_level_unit(self) -> None:
        config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
        hooks = {hook["id"]: hook for repo in config["repos"] for hook in repo["hooks"]}
        assert hooks["tach-modules-declared"]["entry"] == "uv run python scripts/hooks/check_tach_modules_declared.py"
        assert hooks["tach-modules-declared"]["always_run"] is True
