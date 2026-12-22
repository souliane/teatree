import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (ROOT / "src", ROOT / "src")
NAMES = {"HUMAN_ONLY_LABELS", "human_only"}
DEFINED_IN = "src/teatree/ticket_intake/intake_routing.py"
READERS = {"src/teatree/ticket_intake/factory_presence.py", "src/teatree/seam_default/config.py"}


def _python_sources() -> dict[str, str]:
    return {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for source in SOURCES
        for path in source.rglob("*.py")
    }


def _imports_the_label(text: str) -> bool:
    return any(
        (isinstance(node, ast.ImportFrom) and NAMES & {alias.name for alias in node.names})
        or (isinstance(node, ast.Attribute) and node.attr in NAMES)
        for node in ast.walk(ast.parse(text))
    )


def test_the_human_only_label_is_spelled_in_one_source_file() -> None:
    spelled = {path for path, text in _python_sources().items() if "t3-human-only" in text.casefold()}

    assert spelled == {DEFINED_IN}


def test_only_intake_reads_the_human_only_label() -> None:
    readers = {path for path, text in _python_sources().items() if _imports_the_label(text)}

    assert readers == READERS
