"""A ``t3 <overlay> …`` command is rendered in one place, under the CLI group and never the stored overlay name."""

import ast
import re

from teatree.config import OverlayEntry
from tests.conformance._src_tree import every_src_module

_HOME = "teatree/config/settings.py"
_ARGV_ECHOES = frozenset(
    {
        "teatree/agent_sandbox/bridge.py",
        "teatree/agent_sandbox/on_behalf_argv.py",
        "teatree/agent_sandbox/t3_shim.py",
        "teatree/agents/agent_t3_forms.py",
        "teatree/agents/coordinator_allowlist_programs.py",
        "teatree/hooks/gate_bypass_detect.py",
    }
)
_BEFORE_GROUP = re.compile(r"(?:^|[\s`'\"(])t3 $")


def renders_a_t3_command(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.JoinedStr)
        and any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and _BEFORE_GROUP.search(part.value) is not None
            and isinstance(following, ast.FormattedValue)
            for part, following in zip(node.values, node.values[1:], strict=False)
        )
        for node in ast.walk(tree)
    )


def test_no_module_but_the_home_interpolates_the_group_of_a_t3_command() -> None:
    sites = {path for path, tree in every_src_module() if renders_a_t3_command(tree)}

    assert sorted(sites - _ARGV_ECHOES) == [_HOME]


def test_a_second_renderer_is_seen() -> None:
    assert renders_a_t3_command(ast.parse('f"`t3 {ticket.overlay} ticket attachments {pk} --fetch`"'))
    assert renders_a_t3_command(ast.parse('f"Fix: t3 {overlay} worktree provision"'))
    assert not renders_a_t3_command(ast.parse('f"run {cmd} on t3"'))


def test_a_stored_overlay_name_renders_under_its_cli_group() -> None:
    assert OverlayEntry.t3_command("t3-teatree", "ticket attachments 315 --fetch") == (
        "t3 teatree ticket attachments 315 --fetch"
    )
    assert OverlayEntry.t3_command("", "questions dismiss 4") == "t3 <overlay> questions dismiss 4"


def test_the_attachment_retry_command_is_spelled_once() -> None:
    spelled = [
        path
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        and any(isinstance(part, ast.Constant) and "ticket attachments " in str(part.value) for part in node.values)
        and any(isinstance(part, ast.Constant) and "--fetch" in str(part.value) for part in node.values)
    ]

    assert spelled == ["teatree/core/models/attachment_manifest.py"]
