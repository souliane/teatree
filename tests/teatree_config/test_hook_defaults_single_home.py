"""Cold hook defaults come from declarations, including when the store is empty."""

import ast
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from hooks.scripts import teatree_settings
from teatree.config import cold_reader
from teatree.config.registries import (
    COLD_HOOK_SETTINGS,
    phase_harness_defaults,
    phase_models,
    pydantic_ai_tier_models,
    tier_effort,
    tier_models,
)

ROOT = Path(__file__).resolve().parents[2]
TYPED_READERS = {
    "teatree_bool_setting",
    "section_bool_setting",
    "bool_setting",
    "str_setting",
    "list_setting",
}


def default_keyword_sites(source: str) -> list[int]:
    tree = ast.parse(source)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id.lstrip("_") in TYPED_READERS)
            or (isinstance(node.func, ast.Attribute) and node.func.attr in TYPED_READERS)
        )
        and any(keyword.arg == "default" for keyword in node.keywords)
    ]


def test_the_scanner_flags_a_planted_literal() -> None:
    assert default_keyword_sites('teatree_bool_setting("x", default=True)') == [1]


def test_the_scanner_flags_a_planted_dynamic_default() -> None:
    assert default_keyword_sites('teatree_bool_setting("x", default=chosen)') == [1]


def test_no_cold_read_site_passes_a_default_keyword() -> None:
    sites = {
        str(path.relative_to(ROOT)): default_keyword_sites(path.read_text())
        for base in (ROOT / "hooks", ROOT / "src")
        for path in base.rglob("*.py")
    }
    assert {path: lines for path, lines in sites.items() if lines} == {}


def test_a_gate_follows_its_registry_default_when_no_row_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(teatree_settings, "_cold_db_bool", lambda _name: None)
    key = "skill_loading_gate_enabled"
    assert teatree_settings.teatree_bool_setting(key) is True
    monkeypatch.setitem(COLD_HOOK_SETTINGS, key, replace(COLD_HOOK_SETTINGS[key], default=False))
    assert teatree_settings.teatree_bool_setting(key) is False


def test_cold_reader_uses_the_declared_default_without_a_caller_literal() -> None:
    assert cold_reader.bool_setting("skill_loading_gate_enabled") is True
    assert cold_reader.str_setting("slack_user_id") == ""
    assert cold_reader.list_setting("notion_write_allowed_roots") == []


def test_cold_reader_does_not_expose_mutable_registry_defaults() -> None:
    value = cold_reader.list_setting("notion_write_allowed_roots")
    value.append("changed")

    assert cold_reader.list_setting("notion_write_allowed_roots") == []


@pytest.mark.parametrize(
    "accessor",
    [tier_models, pydantic_ai_tier_models, tier_effort, phase_models, phase_harness_defaults],
)
def test_registry_model_maps_are_independent_copies(accessor: Callable[[], dict[str, str]]) -> None:
    original = dict(accessor())
    first = accessor()
    first["__test_mutation__"] = "changed"
    assert accessor() == original


def test_an_unimportable_registry_keeps_a_gate_armed(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(_name: str) -> object:
        raise ModuleNotFoundError

    monkeypatch.setattr(cold_reader, "import_module", unavailable)
    assert cold_reader.bool_setting("skill_loading_gate_enabled") is True
