"""That a forge delivery arrived is counted in one place and read in one place, so no second answer can drift.

``ingest`` is the only writer: the relay pull, the HTTP receiver and the spool drain all end there, so one count
covers every route. The health collector is the only reader, and the kind is spelled in the counting module alone.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

_KIND = ":arrived:"
_NAME = "arrival_kind"
_READER = "last_windows"
_HOME = "teatree/core/intake/forge_ingest_counting.py"
_WRITER = "teatree/core/views/_webhook_persistence.py"
_HEALTH = "teatree/core/factory/gitlab_events_health.py"


def _relative(path: Path) -> str:
    return path.relative_to(SRC_DIR.parent).as_posix()


def _spells_the_kind(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and _KIND in node.value
        for node in ast.walk(tree)
    )


def _names_the_kind(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == _NAME)
        or (isinstance(node, ast.FunctionDef) and node.name == _NAME)
        or (isinstance(node, ast.alias) and node.name == _NAME)
        or (isinstance(node, ast.Attribute) and node.attr == _NAME)
        for node in ast.walk(tree)
    )


def _reads_the_last_arrivals(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == _READER
        for node in ast.walk(tree)
    )


def test_the_kind_is_spelled_in_the_counting_module_alone() -> None:
    assert [_relative(path) for path, tree in src_modules() if _spells_the_kind(tree)] == [_HOME]


def test_only_ingest_writes_it_and_only_the_health_collector_reads_it() -> None:
    naming = {_relative(path) for path, tree in src_modules() if _names_the_kind(tree)}

    assert naming == {_HOME, _WRITER, _HEALTH}


def test_only_the_health_collector_asks_when_deliveries_last_arrived() -> None:
    assert [_relative(path) for path, tree in src_modules() if _reads_the_last_arrivals(tree)] == [_HEALTH]


def test_a_second_spelling_a_second_writer_and_a_second_reader_are_seen() -> None:
    assert _spells_the_kind(ast.parse('count_ingest(f"gitlab:arrived:{digest}")'))
    assert not _spells_the_kind(ast.parse('count_ingest("gitlab:received")'))
    assert _names_the_kind(ast.parse("from teatree.core.intake.forge_ingest_counting import arrival_kind"))
    assert _names_the_kind(ast.parse("count_ingest(counting.arrival_kind(forge, path))"))
    assert _names_the_kind(ast.parse("def arrival_kind(forge, path): ..."))
    assert _reads_the_last_arrivals(ast.parse("ForgeIngestCounter.objects.last_windows(kinds)"))
    assert not _reads_the_last_arrivals(ast.parse("ForgeIngestCounter.objects.counts_since(moment)"))
