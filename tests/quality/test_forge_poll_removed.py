# test-path: cross-cutting
"""The forge poll is gone: no module, loop, setting, preset row, tach entry or doc still names it."""

import importlib.util
import tomllib
from pathlib import Path

import pytest

from teatree.loops.registry import iter_loops

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REMOVED = "forge" + "_poll"
_KEPT = "inbox"
_DOC_SURFACES = ("README.md", "tach.toml", "docs", "src/teatree")
_FROZEN_HISTORY = _REPO_ROOT / "src" / "teatree" / "core" / "migrations"


def _defaults() -> dict[str, dict[str, object]]:
    return tomllib.loads((_REPO_ROOT / "src/teatree/config/defaults.toml").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("module", "exists"),
    [
        (f"teatree.{_REMOVED}", False),
        (f"teatree.loops.{_REMOVED}_job", False),
        (f"teatree.loops.{_REMOVED}", False),
        (f"teatree.loops.{_KEPT}", True),
    ],
)
def test_no_forge_poll_module_is_left(module: str, *, exists: bool) -> None:
    spec = importlib.util.find_spec(module)
    assert (spec is not None and spec.origin is not None) is exists


def test_no_loop_is_named_forge_poll() -> None:
    names = {loop.name for loop in iter_loops()}
    assert _KEPT in names
    assert _REMOVED not in names


@pytest.mark.parametrize("table", ["loops", "loop_presets"])
def test_the_shipped_defaults_carry_no_forge_poll_row(table: str) -> None:
    rows = _defaults()[table]
    assert _KEPT in rows
    assert _REMOVED not in rows


def _surface_files() -> list[Path]:
    files = []
    for name in _DOC_SURFACES:
        root = _REPO_ROOT / name
        candidates = [root] if root.is_file() else sorted(root.rglob("*"))
        files += [p for p in candidates if p.is_file() and p.suffix in {".md", ".toml", ".py"}]
    return [p for p in files if _FROZEN_HISTORY not in p.parents]


def test_no_doc_config_or_source_file_names_forge_poll() -> None:
    files = _surface_files()
    assert any(p.name == "loop-topology.md" for p in files)
    offenders = [str(p.relative_to(_REPO_ROOT)) for p in files if _REMOVED in p.read_text(encoding="utf-8")]
    assert offenders == []
