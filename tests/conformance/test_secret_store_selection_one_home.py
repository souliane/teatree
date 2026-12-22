"""The factory database holds no secret: no module declares or reads a secret row, seals a value or reads a selector."""

import ast
from pathlib import Path

from tests._factory_owned import SRC_ROOT, instance_sources

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTANCE_ROOT = SRC_ROOT
MIGRATIONS = INSTANCE_ROOT / "ops" / "migrations"
RETIRED_SELECTOR = "FACTORY_SECRET_STORE"
THE_ROWS = frozenset({"FactorySecret", "CachedSecret"})


def _modules() -> list[Path]:
    return [path for path in instance_sources() if "migrations" not in path.parts]


def _names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return (
        {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        | {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        | {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
        | {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
    )


def _strings(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}


def _created_models(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        keyword.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "CreateModel"
        for keyword in node.keywords
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
    }


def test_no_module_declares_or_reads_a_secret_row() -> None:
    assert [path.relative_to(REPO_ROOT) for path in _modules() if _names(path) & THE_ROWS] == []


def test_no_module_opens_a_sealed_value() -> None:
    sealers = [
        path.relative_to(REPO_ROOT)
        for path in _modules()
        if any(module.endswith(".aead") for module in _imported_modules(path))
    ]

    assert sealers == []


def test_no_migration_creates_either_secret_table() -> None:
    created = set().union(*(_created_models(path) for path in MIGRATIONS.glob("0*.py")))

    assert created, "the scan read no model creation, so it would judge nothing"
    assert created & THE_ROWS == set()


def test_no_module_reads_the_retired_store_selector() -> None:
    assert [path.relative_to(REPO_ROOT) for path in _modules() if RETIRED_SELECTOR in _strings(path)] == []
