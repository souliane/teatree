"""A Slack event enters the ledger through ``ingest`` from one module only: ``loops/slack_inbound.py``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

HOME = "loops/slack_inbound.py"


def _names_slack(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value == "slack"
    return isinstance(node, ast.Attribute) and node.attr == "SLACK"


def _slack_records(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Name) and func.id == "IngestionRecord") and not (
            isinstance(func, ast.Attribute) and func.attr == "IngestionRecord"
        ):
            continue
        keyword = next((kw.value for kw in node.keywords if kw.arg == "source"), None)
        first = node.args[0] if node.args else None
        if any(value is not None and _names_slack(value) for value in (keyword, first)):
            lines.append(node.lineno)
    return lines


def test_only_the_slack_inbound_module_ingests_a_slack_record() -> None:
    found = {
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if _slack_records(tree) and str(path.relative_to(SRC_DIR)) != HOME
    }

    assert found == set()


def test_the_home_module_does_ingest_a_slack_record() -> None:
    assert _slack_records(ast.parse((SRC_DIR / HOME).read_text(encoding="utf-8")))


def test_the_scan_sees_a_second_slack_ingest_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "from x import IngestionRecord, IncomingEvent\n"
        "a = IngestionRecord(source='slack', idempotency_key='k')\n"
        "b = IngestionRecord(IncomingEvent.Source.SLACK, 'k')\n"
        "c = IngestionRecord(source='gitlab', idempotency_key='k')\n",
        encoding="utf-8",
    )

    assert _slack_records(ast.parse(planted.read_text(encoding="utf-8"))) == [2, 3]
