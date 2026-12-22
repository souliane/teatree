"""One path writes a secret into Secret Manager: the secret writer's store, reached only through ``store_value``."""

import ast
import re
from pathlib import Path

import pytest

from tests.conformance._src_tree import python_files

_ROOT = Path(__file__).resolve().parents[2]
_SOURCES = ("src", "scripts", "deploy", "dev", "hooks")
_STORE = Path("src/teatree/secret_writer/store.py")
_SEAM = Path("src/teatree/ops/models/user_secret.py")
_COMMAND_SEPARATOR = r"(?:['\"]?\s+['\"]?|['\"]\s*,\s*['\"])"
_WRITE_OPERATION = re.compile(
    rf":addVersion|\?secretId=|\bsecrets{_COMMAND_SEPARATOR}create\b|\bversions{_COMMAND_SEPARATOR}add\b"
    r"|add_secret_version|create_secret\b"
    r"|SecretManagerServiceClient"
)
_TEXT_SUFFIXES = frozenset({".py", ".sh", ".bash", ".yaml", ".yml", ".toml", ".json", ""})


def _files() -> list[Path]:
    return [
        path
        for source in _SOURCES
        for path in sorted((_ROOT / source).rglob("*"))
        if path.is_file() and path.suffix in _TEXT_SUFFIXES and "__pycache__" not in path.parts
    ]


def _write_operations(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8").replace("\\\n", "")
    except UnicodeDecodeError:
        return []
    return [match.group(0) for match in _WRITE_OPERATION.finditer(text)]


def _writer_puts(tree: ast.AST) -> int:
    return sum(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "put"
        and isinstance(node.func.value, ast.Call)
        and isinstance(node.func.value.func, ast.Name)
        and node.func.value.func.id == "SecretWriterClient"
        for node in ast.walk(tree)
    )


def _functions_putting(tree: ast.Module) -> set[str]:
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    return {node.name for node in ast.walk(tree) if isinstance(node, functions) and _writer_puts(node)}


def test_only_the_secret_writer_store_calls_a_secret_manager_write() -> None:
    writing = {str(path.relative_to(_ROOT)) for path in _files() if _write_operations(path)}

    assert writing == {str(_STORE)}


def test_only_store_value_hands_a_value_to_the_secret_writer() -> None:
    putting = {
        str(path.relative_to(_ROOT)): _functions_putting(tree)
        for path in python_files(_ROOT / "src")
        if _writer_puts(tree := ast.parse(path.read_text(encoding="utf-8")))
    }

    assert putting == {str(_SEAM): {"store_value"}}


@pytest.mark.parametrize(
    "planted",
    [
        'requests.post(f"{base}/secrets/{name}:addVersion")',
        "client.add_secret_version(parent=name, payload=payload)",
        "subprocess.run(['gcloud', 'secrets', 'create', name])",
        "run('gcloud secrets versions add NAME --data-file=-')",
        "gcloud 'secrets' \"create\" NAME",
        "gcloud secrets versions \\\n    add NAME",
    ],
)
def test_the_scan_sees_a_second_write_in_any_spelling(planted: str, tmp_path: Path) -> None:
    second = tmp_path / "second_writer.py"
    second.write_text(planted, encoding="utf-8")

    assert _write_operations(second)


def test_the_scan_ignores_unrelated_version_sets(tmp_path: Path) -> None:
    versions = tmp_path / "versions.py"
    versions.write_text("versions.add(version)\n", encoding="utf-8")

    assert _write_operations(versions) == []


def test_the_scan_sees_a_second_function_handing_a_value_to_the_writer() -> None:
    tree = ast.parse("def elsewhere(v):\n    return SecretWriterClient().put('gitlab', 'amy', None, v)\n")

    assert _functions_putting(tree) == {"elsewhere"}
