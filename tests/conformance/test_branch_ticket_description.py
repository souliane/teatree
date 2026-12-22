"""Signal delivery and backfill share the reader and guarded write for a ticket's description."""

import ast
from pathlib import Path


def test_signal_and_backfill_use_the_same_forge_description_writer() -> None:
    core = Path(__file__).resolve().parents[2] / "src/teatree/core"
    callers = set()
    for module in ("issue_title.py", "signals.py", "management/commands/ticket_backfill_titles.py"):
        tree = ast.parse((core / module).read_text(encoding="utf-8"))
        calls = {ast.unparse(node.func).rsplit(".", 1)[-1] for node in ast.walk(tree) if isinstance(node, ast.Call)}
        if module != "issue_title.py":
            assert not calls & {"fetch_pr_message", "stamp_issue_title", "get_issue"}
        if "fill_ticket_description" in calls:
            callers.add(module)
    assert callers == {"signals.py", "management/commands/ticket_backfill_titles.py"}
