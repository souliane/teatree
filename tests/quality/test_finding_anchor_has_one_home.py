# test-path: cross-cutting
"""Fitness function: where a finding points is rendered in ``finding_anchor.py`` only.

A second spelling rendered ``:0`` for a finding with no line. The scan flags any f-string ``{X}:{Y}`` whose ``Y``
names a line outside the home; each allowlisted module is a source-code location or an inline-only anchor, never a
rendered finding. The bullet that lists a finding in a review's body is ``summary_bullet``'s, guarded by
``tests/conformance/test_summary_bullet_has_one_home.py``.
"""

import ast
from pathlib import Path

from teatree.core.modelkit.finding_anchor import finding_anchor

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = "core/modelkit/finding_anchor.py"
_LINE_NAMES = frozenset({"lineno", "line_no", "line_number"})
_NOT_A_FINDING = frozenset(
    {
        "box_probe/write_window_guard.py",
        "cli/push_gate_tools.py",
        "cli/review/post_impl.py",
        "cli/review/postable_gate.py",
        "cli/review/todo_gate.py",
        "config/override_reader.py",
        "core/admission_hooks.py",
        "core/gates/critic_gate.py",
        "eval/loader.py",
        "hooks/portable/check_broad_except.py",
        "hooks/portable/check_no_silent_skip.py",
        "hooks/raw_issue_write_sources.py",
        "mcp/review_write_tools.py",
        "owner_asks/verify.py",
        "quality/eval_lane_vocabulary.py",
        "quality/flag_stage_prose.py",
        "quality/incompleteness_markers.py",
        "quality/revert_sweep.py",
        "quality/review_evidence.py",
        "quality/select_for_update_audit.py",
        "quality/skill_cli_ratchet.py",
        "quality/worktree_recipe_tracking.py",
        "skill_support/ref_validator.py",
        "utils/compose_contract.py",
    }
)


def _identifier(node: ast.expr) -> str:
    value = node.value if isinstance(node, ast.FormattedValue) else None
    if isinstance(value, ast.Attribute):
        return value.attr
    if isinstance(value, ast.Name):
        return value.id
    if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant):
        return str(value.slice.value)
    return ""


def _names_a_line(node: ast.expr) -> bool:
    name = _identifier(node)
    return name == "line" or name.endswith("_line") or name in _LINE_NAMES


def _text(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _renders_an_anchor(parts: list[ast.expr]) -> bool:
    return any(
        isinstance(location, ast.FormattedValue) and _text(colon) == ":" and _names_a_line(line)
        for location, colon, line in zip(parts, parts[1:], parts[2:], strict=False)
    )


def _renders_a_location(source: str) -> bool:
    return any(
        _renders_an_anchor(node.values) for node in ast.walk(ast.parse(source)) if isinstance(node, ast.JoinedStr)
    )


def _rendering_modules() -> set[str]:
    return {
        str(path.relative_to(_SRC))
        for path in _SRC.rglob("*.py")
        if _renders_a_location(path.read_text(encoding="utf-8"))
    }


def test_no_module_renders_a_finding_location_outside_its_home() -> None:
    assert _rendering_modules() - _NOT_A_FINDING - {_HOME} == set()


def test_every_allowlisted_module_still_renders_a_location() -> None:
    assert _NOT_A_FINDING - _rendering_modules() == set()


def test_the_scan_sees_every_hand_rolled_spelling() -> None:
    planted = (
        'f"- `{item.path}:{item.line}`: {item.body}"',
        "f\"- `{row['file']}:{row['line']}`: {row['summary']}\"",
        'f"- `{path}:{line}`: {body}"',
        'f"{self.file}:{self.line}"',
    )
    assert all(_renders_a_location(source) for source in planted)
    assert not _renders_a_location('f"- `{finding_anchor(item.path, item.line)}`: {item.body}"')


def test_the_anchor_names_the_line_only_when_there_is_one_and_the_file_only_when_there_is_one() -> None:
    assert finding_anchor("a.py", 9) == "a.py:9"
    assert finding_anchor("a.py", 0) == "a.py"
    assert finding_anchor("", 0) == ""
    assert finding_anchor("", 9) == ""
