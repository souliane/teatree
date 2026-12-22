"""Pre-commit hook: every top-level teatree module must be declared in tach.toml.

tach silently ignores any top-level unit — directory **package** *or*
single-file **module** — that has no ``[[modules]]`` entry: its cross-layer
imports are unconstrained, so a whole subsystem can drift with a green
``tach check``. This guard fails the commit when a top-level unit under
``src/teatree/`` has no matching ``teatree.<name>`` module path, for a package
and a single-file module alike.

Exit code 0 = every unit declared, 1 = undeclared unit(s).
"""

import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = REPO_ROOT / "src" / "teatree"
TACH_TOML = REPO_ROOT / "tach.toml"


def declared_module_paths() -> set[str]:
    data = tomllib.loads(TACH_TOML.read_text(encoding="utf-8"))
    return {module["path"] for module in data.get("modules", [])}


def _dotted(package: Path) -> str:
    return ".".join(package.relative_to(PACKAGE_ROOT.parent).parts)


def top_level_packages(package: Path | None = None) -> set[str]:
    package = package or PACKAGE_ROOT
    return {
        f"{_dotted(package)}.{child.name}"
        for child in package.iterdir()
        if child.is_dir() and (child / "__init__.py").is_file()
    }


def top_level_modules(package: Path | None = None) -> set[str]:
    package = package or PACKAGE_ROOT
    return {
        f"{_dotted(package)}.{child.stem}"
        for child in package.iterdir()
        if child.is_file() and child.suffix == ".py" and not child.stem.startswith("__")
    }


def top_level_units(package: Path | None = None) -> set[str]:
    return top_level_packages(package) | top_level_modules(package)


def undeclared_units() -> list[str]:
    declared = declared_module_paths()
    return sorted(unit for unit in top_level_units() if unit not in declared)


def main() -> int:
    missing = undeclared_units()
    if not missing:
        return 0
    print("tach.toml is missing [[modules]] entries for these units:")
    for unit in missing:
        print(f"  - {unit}")
    print("\nUndeclared top-level packages/modules are unconstrained by tach.")
    print("Add a [[modules]] entry with the correct layer and depends_on before committing.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
