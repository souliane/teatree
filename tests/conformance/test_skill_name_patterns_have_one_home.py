"""A skill name that becomes a folder is checked by one pattern; the other skill patterns match labels or headers."""

import ast

from tests.conformance._src_tree import package_modules

SKILL_PATTERNS = {
    "harness_skills.py::_SKILL_NAME": "the one pattern a skill folder name must match",
    "core/telemetry/skill_assurance.py::_SAFE_SKILL_NAME": "a telemetry label, which keeps the ':' of a namespace",
    "dash/skills.py::_SAFE_SKILL": "a name shown on the dashboard, which keeps ':', '/' and '.'",
    "agents/context_budget.py::_SKILL_HEADER_RE": "the header line of an embedded skill, not a name",
}


def _compiles_a_pattern(value: ast.expr | None) -> bool:
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "compile"
        and isinstance(value.func.value, ast.Name)
        and value.func.value.id == "re"
    )


def _skill_patterns(trees: dict[str, ast.Module]) -> set[str]:
    return {
        f"{path}::{target.id}"
        for path, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and _compiles_a_pattern(node.value)
        for target in node.targets
        if isinstance(target, ast.Name) and "SKILL" in target.id.upper()
    }


def test_only_the_listed_modules_compile_a_skill_pattern() -> None:
    assert _skill_patterns(package_modules()) == set(SKILL_PATTERNS)


def test_the_scan_sees_a_second_skill_name_pattern() -> None:
    planted = {"install.py": ast.parse('import re\n_SKILL_FOLDER = re.compile(r"[a-z]+")\nOTHER = re.compile("x")')}

    assert _skill_patterns(planted) == {"install.py::_SKILL_FOLDER"}
