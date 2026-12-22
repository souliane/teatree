"""An operation the Notion connector does not offer is named as a gap in its documentation until a tool offers it."""

import re

import pytest

from tests.conformance._src_tree import REPO_ROOT

_TOOLS = REPO_ROOT / "src/teatree/mcp/services_notion.py"
_COMMANDS = sorted((REPO_ROOT / "src/teatree/cli").glob("notion*.py"))
_DOC = REPO_ROOT / "docs/blueprint/notion-surface.md"


@pytest.mark.parametrize("operation", ["search", "move", "duplicate"])
def test_an_operation_is_either_offered_or_stated_as_a_gap(operation: str) -> None:
    tools = set(re.findall(r'name="notion_(\w+)"', _TOOLS.read_text(encoding="utf-8")))
    commands = {
        name for path in _COMMANDS for name in re.findall(r'\.command\("([\w-]+)"', path.read_text(encoding="utf-8"))
    }
    offered = operation in tools | commands
    stated = f"no `{operation}`" in _DOC.read_text(encoding="utf-8")

    assert offered != stated
