# test-path: cross-cutting — walks every hooks/scripts module and its importers; no single-module mirror.
"""Every module under ``hooks/scripts`` is imported by shipped code or named by the hook wiring.

A hook module nothing imports and no registration names is a check that never runs.
"""

import ast
import subprocess
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, import_targets, parsed_file, python_files

_SCRIPTS = REPO_ROOT / "hooks" / "scripts"
_SHIPPED_ROOTS = ("hooks", "src", "scripts")
_WIRING_SUFFIXES = (".json", ".sh", ".toml", ".yaml", ".yml")


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)


def _hook_modules() -> dict[str, Path]:
    return {_module_name(path): path for path in python_files(_SCRIPTS) if path.name != "__init__.py"}


def _shipped_files() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", *_SHIPPED_ROOTS],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [REPO_ROOT / name for name in listed.split("\0") if name and (REPO_ROOT / name).is_file()]


def _names_used_by(path: Path) -> set[str]:
    if path.suffix != ".py":
        return {path.read_text(encoding="utf-8", errors="ignore")} if path.suffix in _WIRING_SUFFIXES else set()
    package = _module_name(path).rpartition(".")[0] if path.is_relative_to(REPO_ROOT) else ""
    used: set[str] = set()
    for node in ast.walk(parsed_file(path)):
        if isinstance(node, ast.ImportFrom):
            targets = import_targets(node, package=package)
            used.update(targets)
            used.update(target.rpartition(".")[0] for target in targets)
        elif isinstance(node, ast.Import):
            used.update(import_targets(node, package=package))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            used.add(node.value)
    return used


def _reached(modules: dict[str, Path], files: list[Path]) -> set[str]:
    reached: set[str] = set()
    for path in files:
        used = _names_used_by(path)
        for module, source in modules.items():
            if source == path:
                continue
            bare = module.rpartition(".")[2]
            if module in used or bare in used or any(module in text or source.name in text for text in used):
                reached.add(module)
    return reached


def test_every_hook_script_module_is_reached_by_shipped_code_or_wiring() -> None:
    modules = _hook_modules()
    assert len(modules) >= 100, sorted(modules)
    unreached = sorted(set(modules) - _reached(modules, _shipped_files()))
    assert not unreached, f"nothing imports or registers these hook modules; wire each one in or delete it: {unreached}"


def test_a_module_only_its_own_tests_name_counts_as_unreached(tmp_path: Path) -> None:
    orphan = tmp_path / "orphan_gate.py"
    orphan.write_text("def handle(data):\n    return True\n", encoding="utf-8")
    wired = tmp_path / "wired_gate.py"
    wired.write_text("def handle(data):\n    return True\n", encoding="utf-8")
    registration = tmp_path / "hooks.json"
    registration.write_text('{"command": "python wired_gate.py"}', encoding="utf-8")
    modules = {"pkg.orphan_gate": orphan, "pkg.wired_gate": wired}
    assert _reached(modules, [orphan, wired, registration]) == {"pkg.wired_gate"}
