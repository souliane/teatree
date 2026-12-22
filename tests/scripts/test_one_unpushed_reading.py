"""One reader answers "which commits does no remote have": ``stranded.Checkout.reading``."""

import ast
from pathlib import Path

import pytest

import teatree

SRC = Path(teatree.__file__).parent
READERS = frozenset({"commits_absent_from_all_remotes", "commits_on_no_live_ref"})
ASKERS = (
    "agents/open_mr_checkout.py",
    "agents/runner.py",
    "agents/interrupted_work.py",
    "started_tickets/drain.py",
    "started_tickets/push_job.py",
    "started_tickets/interrupted_push.py",
    "started_tickets/delivery.py",
    "core/management/commands/_ship/gates.py",
)


def _names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.FunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.ImportFrom | ast.Import):
            names.update(alias.name.rsplit(".", 1)[-1] for alias in node.names)
    return names


@pytest.mark.parametrize("relative", ASKERS)
def test_no_asker_reads_the_remote_by_itself(relative: str) -> None:
    path = SRC / relative
    assert path.is_file(), f"{relative} moved: name its new home in ASKERS"
    assert not _names(path) & READERS, f"{relative} must ask stranded.Checkout.reading, not read the remote itself"


def test_the_one_reader_exists() -> None:
    assert "reading" in _names(SRC / "started_tickets/stranded.py")
