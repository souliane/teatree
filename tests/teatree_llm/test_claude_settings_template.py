"""The committed harness settings: one reader each, one hook writer, no factory spawn adding an attribution line."""

import ast
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions

import teatree
from teatree.agents.claude_cli_spawn import with_factory_spawn_settings
from teatree.llm import claude_settings_template
from tests.conformance._src_tree import calling_sites, every_src_module

_SOURCE_ROOT = Path(teatree.__file__).parent
_HOME = "llm/claude_settings_template.py"
_OWNED = frozenset(
    {
        "attribution",
        "claude-settings.template.json",
        "hooks/factory-hooks.json",
        "factory-hooks.json",
        "${FACTORY_SRC_DIR}",
    }
)


def _spells_an_owned_name(source: str) -> bool:
    return any(isinstance(node, ast.Constant) and node.value in _OWNED for node in ast.walk(ast.parse(source)))


def test_the_shipped_attribution_is_empty_for_commits_and_pull_requests() -> None:
    assert claude_settings_template.shipped_attribution_settings() == {"attribution": {"commit": "", "pr": ""}}


def test_an_unreadable_template_stops_the_spawn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(claude_settings_template, "shipped_template_path", lambda: tmp_path / "absent.json")

    with pytest.raises(FileNotFoundError):
        with_factory_spawn_settings(ClaudeAgentOptions())


def test_the_template_name_and_the_attribution_setting_have_one_home() -> None:
    homes = {
        str(path.relative_to(_SOURCE_ROOT))
        for path in _SOURCE_ROOT.rglob("*.py")
        if _spells_an_owned_name(path.read_text(encoding="utf-8"))
    }

    assert homes == {_HOME}


@pytest.mark.parametrize(
    "second_definition",
    ['{"attribution": {"commit": "x"}}', 'repo / "deploy" / "claude-settings.template.json"'],
)
def test_a_second_definition_is_caught(second_definition: str) -> None:
    assert _spells_an_owned_name(second_definition)


def test_the_hook_set_has_one_renderer_and_one_writer() -> None:
    assert calling_sites("factory_hook_settings") == [
        "teatree/cli/setup/plugin_registrar.py",
        "teatree/eval/production_hook_bridge.py",
        "teatree/eval/production_hooks.py",
    ]
    assert calling_sites("write_factory_hooks") == ["teatree/boot/agent_home.py", "teatree/cli/setup/command.py"]


def _readers_of(name: str) -> list[str]:
    return [
        path
        for path, tree in every_src_module()
        if any(
            (isinstance(node, ast.ImportFrom) and any(alias.name == name for alias in node.names))
            or (isinstance(node, ast.Attribute) and node.attr == name)
            for node in ast.walk(tree)
        )
    ]


def test_no_module_but_the_home_reads_the_root_token_and_two_name_the_manifest_path() -> None:
    assert _readers_of("TREE_ROOT_TOKEN") == []
    assert _readers_of("FACTORY_HOOKS_RELATIVE") == ["teatree/boot/agent_home.py", "teatree/eval/verdict_cache.py"]
