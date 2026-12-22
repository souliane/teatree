import ast
from pathlib import Path

import pytest

import teatree
from teatree.agents.agent_t3_forms import ProviderReachingFormError, agent_form

_SRC = Path(teatree.__file__).parent
_HOME = _SRC / "agents" / "agent_t3_forms.py"


class TestAgentForm:
    def test_the_tokens_report_gets_the_stored_view(self) -> None:
        assert agent_form("tokens", ["--json"]) == ["--json", "--cached"]

    def test_a_form_already_cached_is_left_as_it_is(self) -> None:
        assert agent_form("tokens", ["--cached", "--json"]) == ["--cached", "--json"]

    @pytest.mark.parametrize("args", [["--token", "sk-x"], ["--token=sk-x"], ["--pick"]])
    def test_a_token_or_a_pin_is_refused(self, args: list[str]) -> None:
        with pytest.raises(ProviderReachingFormError, match="may not take a token or pin a choice"):
            agent_form("tokens", args)

    def test_any_other_command_passes_unchanged(self) -> None:
        assert agent_form("cost", ["--json"]) == ["--json"]


def _defines_the_cached_rule(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Dict)
        and any(
            isinstance(key, ast.Constant)
            and key.value == "tokens"
            and isinstance(value, ast.Constant)
            and value.value == "--cached"
            for key, value in zip(node.keys, node.values, strict=True)
        )
        for node in ast.walk(tree)
    )


def test_the_rule_that_tokens_needs_cached_has_one_home() -> None:
    homes = [path for path in _SRC.rglob("*.py") if _defines_the_cached_rule(ast.parse(path.read_text()))]

    assert homes == [_HOME]
