"""A standing rule has one home, the `Directive` ledger, one reader for the turn header, and no memory file."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENTS_PACKAGE = ROOT / "src" / "teatree" / "agents"
HEADER_READER = "standing_rules.py"
HEADER_MODULES = (
    *sorted(AGENTS_PACKAGE.glob("coordinator*.py")),
    AGENTS_PACKAGE / "coordinating_phase_block.py",
    AGENTS_PACKAGE / "decision_brief.py",
    AGENTS_PACKAGE / "fleet_snapshot.py",
    AGENTS_PACKAGE / HEADER_READER,
)

_WRITES_A_MEMORY_FILE = re.compile(
    r"\b(write|writes|writing|save|saves|store|stores|put|add|adds|append|create|record|records)\b[^.\n]{0,60}"
    r"\b(memory files?|memory entry|memory entries|MEMORY\.md|auto-memory|harness memory)",
    re.IGNORECASE,
)
_FORBIDS_IT = re.compile(r"\b(no|never|not|none|nothing|without|neither|stops?)\b|n't", re.IGNORECASE)


def _reads_directive(path: Path) -> bool:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name) and node.id == "Directive":
            return True
        if isinstance(node, ast.ImportFrom | ast.Import) and any(
            "directive" in (alias.name or "").lower() for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and "directive" in (node.module or "").lower():
            return True
    return False


def _text_files() -> list[Path]:
    return [
        *sorted((ROOT / "skills").rglob("*.md")),
        *sorted((ROOT / "agents").glob("*.md")),
        *sorted(AGENTS_PACKAGE.glob("*.py")),
    ]


def test_only_the_standing_rules_module_reads_directive_for_the_turn_header() -> None:
    readers = sorted(path.name for path in HEADER_MODULES if _reads_directive(path))

    assert readers == [HEADER_READER]


def test_no_skill_or_agent_text_tells_an_agent_to_write_a_memory_file() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()[:120]}"
        for path in _text_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _WRITES_A_MEMORY_FILE.search(line) and not _FORBIDS_IT.search(line)
    ]

    assert offenders == []


def test_the_attended_session_memory_rule_sends_a_rule_to_the_factory_as_a_directive() -> None:
    text = (ROOT / "skills/interactive/references/attended-session-rules.md").read_text(encoding="utf-8")
    section = text.split("## Memory and promotion", 1)[1]

    reference = (ROOT / "skills/interactive/references/factory-host-session.md").read_text(encoding="utf-8")

    assert "record it in the factory as a directive" in section
    assert "factory-host-session.md" in section
    assert "t3 directive capture" in reference
