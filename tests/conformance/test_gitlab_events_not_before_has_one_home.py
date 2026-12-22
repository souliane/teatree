"""Whether a pulled message is older than its subscription's not-before mark is decided and recorded in one place.

The walk covers every package under ``src/``, the overlay's own settings module included: a second copy of the
folder name that one rename leaves behind would restart the mark at 'now' and drop the real backlog.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, every_src_module

_ALL_SRC = REPO_ROOT / "src"
_HOME = "teatree/loop/scanners/gitlab_events.py"
_NAME_HOME = "teatree/paths.py"
_SETTINGS = "settings.py"
_SETTING = "GITLAB_EVENTS_WATERMARK_DIR"
_FOLDER = "gitlab-events-not-before"
_WRITER = "record_events_not_before"


def _names_the_watermark(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Attribute) and node.attr == _SETTING)
        or (isinstance(node, ast.Name) and node.id == _SETTING)
        or (isinstance(node, ast.Constant) and node.value == _SETTING)
        for node in ast.walk(tree)
    )


def _spells_the_folder(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == _FOLDER for node in ast.walk(tree))


def test_only_the_pull_consumer_reads_where_the_watermark_is_kept() -> None:
    sites = {path for path, tree in every_src_module() if _names_the_watermark(tree)}

    assert _HOME in sites
    assert {path for path in sites if path != _HOME and Path(path).name != _SETTINGS} == set()


def test_the_folder_name_is_spelled_in_one_module_of_all_src() -> None:
    assert [path for path, tree in every_src_module() if _spells_the_folder(tree)] == [_NAME_HOME]


def _calls_the_mark_writer(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == _WRITER)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == _WRITER)
        )
        for node in ast.walk(tree)
    )


def test_only_the_pull_consumer_moves_the_mark() -> None:
    assert [path for path, tree in every_src_module() if _calls_the_mark_writer(tree)] == [_HOME]


def test_a_second_mark_writer_is_seen() -> None:
    assert _calls_the_mark_writer(ast.parse("gitlab_events.record_events_not_before(path, now)"))
    assert not _calls_the_mark_writer(ast.parse("events_not_before(path)"))


def test_the_walk_reaches_the_core_settings() -> None:
    walked = {path for path, _ in every_src_module()}

    assert "teatree/settings.py" in walked
    assert all((_ALL_SRC / path).is_file() for path in walked)


def test_a_second_reader_is_seen() -> None:
    assert _names_the_watermark(ast.parse("directory = settings.GITLAB_EVENTS_WATERMARK_DIR"))
    assert not _names_the_watermark(ast.parse("directory = settings.WEBHOOK_SPOOL_DIR"))


def test_a_second_spelling_is_seen() -> None:
    assert _spells_the_folder(ast.parse('directory = root / "gitlab-events-not-before"'))
    assert not _spells_the_folder(ast.parse('directory = root / "webhook-spool"'))
