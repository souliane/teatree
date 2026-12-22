"""One reader owns the listener heartbeat wire format for every health and catch-up consumer."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files


def test_only_the_listener_heartbeat_module_interprets_its_legacy_stamp() -> None:
    source = Path(__file__).resolve().parents[2] / "src" / "teatree"
    readers = set()
    for path in python_files(source):
        text = path.read_text(encoding="utf-8")
        if "legacy_updated_at" in text and any(
            isinstance(node, ast.Constant) and node.value == "legacy_updated_at" for node in ast.walk(ast.parse(text))
        ):
            readers.add(path.relative_to(source))
    assert readers == {Path("backends/slack/listener_heartbeat.py")}
