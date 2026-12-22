"""An issued-token shape is defined once, in ``teatree.utils.command_redaction``; every content gate reads it."""

import ast
from pathlib import Path

import teatree
from teatree.hooks import privacy_generic_detectors, publish_surface
from teatree.utils import command_redaction
from tests.conformance._src_tree import python_files

ROOT = Path(teatree.__file__).parent
HOME = "utils/command_redaction.py"
ISSUER_PREFIXES = ("glpat-", "xox", "ghp_", "github_pat_", "sk-")
OTHER_PURPOSE = {
    "backends/slack/token_validation.py": "the whole-value type check of a configured Slack token",
    "cli/slack/setup.py": "the whole-value type check of a pasted Slack bot token",
    "hooks/secret_file_print_detect.py": "a pasted token operand of a shell echo, matched at any length",
    "user_secrets/claude_relogin.py": "the sign-in token the login command prints, read from its own output",
}


def _compiled_patterns(source: str) -> list[str]:
    patterns = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "compile" and node.args:
            first = node.args[0]
            parts = first.values if isinstance(first, ast.JoinedStr) else [first]
            patterns.append("".join(p.value for p in parts if isinstance(p, ast.Constant) and isinstance(p.value, str)))
    return patterns


def _token_shape_definers() -> list[str]:
    found = []
    for path in python_files(ROOT):
        relative = path.relative_to(ROOT).as_posix()
        patterns = _compiled_patterns(path.read_text(encoding="utf-8"))
        if any(prefix in pattern for pattern in patterns for prefix in ISSUER_PREFIXES):
            found.append(relative)
    return found


def test_only_the_home_and_the_named_other_purposes_compile_a_token_shape() -> None:
    assert sorted(_token_shape_definers()) == sorted([HOME, *OTHER_PURPOSE])


def test_the_publish_and_privacy_gates_read_the_one_definition() -> None:
    assert command_redaction.TOKEN_LITERAL in publish_surface._SECRET_PATTERNS
    assert privacy_generic_detectors.TOKEN_LITERAL is command_redaction.TOKEN_LITERAL


def test_the_one_definition_matches_every_shape_the_four_old_ones_did() -> None:
    samples = (
        "ghp_" + "a" * 6,
        "github_pat_" + "b" * 6,
        "glpat-" + "c" * 6,
        "xoxb-" + "d" * 6,
        "sk-" + "e" * 10,
        "sk-ant-api03-" + "f" * 16,
        "AKIA" + "G" * 16,
        "AIza" + "h" * 35,
    )
    assert [sample for sample in samples if not command_redaction.has_token_shape(sample)] == []


def test_the_detector_finds_a_planted_definition() -> None:
    assert _compiled_patterns('import re\nX = re.compile(r"glpat-[\\w]{20,}")\n') == ["glpat-[\\w]{20,}"]
