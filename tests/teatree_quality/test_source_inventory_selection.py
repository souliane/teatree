"""Source-reading overlay invariants survive selection without import-graph edges."""

from pathlib import Path

import pytest

from teatree.quality.affected_tests import SurfaceSelection, build_force_keep, classify_selection, merge_request_verdict
from teatree.quality.changed_set import ChangedSet, ChangeEntry


def test_a_moved_overlay_producer_keeps_its_source_invariants_when_tach_selects_neither() -> None:
    root = Path("/nonexistent")
    changed = ChangedSet(
        entries=(
            ChangeEntry(status="M", path="src/teatree/started_tickets/parks.py"),
            ChangeEntry(status="M", path="src/teatree/started_tickets/recovery.py"),
        ),
        base_ref="origin/main",
    )
    verdict = merge_request_verdict(changed, surface=SurfaceSelection())
    keep = build_force_keep(
        root, verdict, reference_reader_lookup=lambda _tokens: (), mirror_lookup=lambda _module: None
    )
    files = [
        "tests/scripts/test_untrusted_text_producers.py",
        "tests/scripts/test_cards_never_park_started_work.py",
        "tests/test_unrelated.py",
    ]

    assert not verdict.full
    assert all(keep.keeps(path, None) for path in files[:2])
    assert not keep.keeps(files[2], None)


@pytest.mark.parametrize(
    ("status", "path", "old_path", "expected"),
    [
        (None, None, None, ()),
        ("M", "docs/guide.md", None, ()),
        ("M", "tests/teatree_agents/test_heartbeat.py", None, ()),
        ("M", "src/teatree/smoke/fixture.json", None, ()),
        ("A", "src/teatree/core/new_producer.py", None, (0, 1)),
        ("M", "src/teatree/started_tickets/parks.py", None, (0, 1)),
        ("D", "src/teatree/core/old_producer.py", None, (0, 1)),
        ("R100", "scripts/moved.py", "src/teatree/core/old_producer.py", (0, 1)),
    ],
    ids=[
        "empty",
        "docs",
        "tests",
        "data",
        "source-added",
        "source-modified",
        "source-deleted",
        "source-renamed-out",
    ],
)
def test_inventory_readers_follow_only_the_source_inputs_they_scan(
    status: str | None, path: str | None, old_path: str | None, expected: tuple[int, ...]
) -> None:
    root = Path("/nonexistent")
    entries = (ChangeEntry(status=status, path=path, old_path=old_path),) if status and path else ()
    verdict = merge_request_verdict(ChangedSet(entries=entries, base_ref="origin/main"), surface=SurfaceSelection())
    keep = build_force_keep(
        root, verdict, reference_reader_lookup=lambda _tokens: (), mirror_lookup=lambda _module: None
    )
    inventories = [
        "tests/scripts/test_untrusted_text_producers.py",
        "tests/scripts/test_cards_never_park_started_work.py",
    ]

    assert [path for path in inventories if keep.keeps(path, None)] == [inventories[index] for index in expected]


@pytest.mark.parametrize(
    ("status", "changed_path", "old_path", "reader"),
    [
        ("M", "src/teatree/probes/sample.py", None, 'ROOT / "src/teatree/probes/sample.py"'),
        ("D", "src/teatree/probes/sample.py", None, '(ROOT / "src" / "teatree" / "probes").glob("*.py")'),
        ("M", "docs/generated/guide.md", None, '(ROOT / "docs" / "generated").iterdir()'),
        ("M", "tests/fixtures/check.py", None, '(ROOT / "tests" / "fixtures").glob("*.py")'),
        ("R100", "docs/archive.md", "assets/probes/old.yaml", '(ROOT / "assets/probes").iterdir()'),
    ],
)
def test_a_merge_request_selects_tests_reading_changed_directories(
    tmp_path: Path, status: str, changed_path: str, old_path: str | None, reader: str
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_inventory.py").write_text(f"def test_inventory():\n    assert {reader}\n")
    (tests / "test_other_package.py").write_text(
        'def test_inventory():\n    assert (ROOT / "src" / "teatree" / "other").glob("*.py")\n'
    )
    changed = ChangedSet(entries=(ChangeEntry(status=status, path=changed_path, old_path=old_path),), base_ref="main")
    keep = build_force_keep(tmp_path, merge_request_verdict(changed, surface=SurfaceSelection()))
    assert keep.keeps("tests/test_inventory.py", None)
    assert not keep.keeps("tests/test_other_package.py", None)


def test_a_local_source_rename_into_the_docs_still_triggers_full_verification() -> None:
    changed = ChangedSet(
        entries=(ChangeEntry(status="R100", path="docs/archive.md", old_path="src/teatree/probes/sample.py"),),
        base_ref="main",
    )
    assert classify_selection(changed, surface=SurfaceSelection()).full


@pytest.mark.parametrize("kind", ["glob", "fixture", "helper"])
def test_a_directory_scan_keeps_the_tests_that_consume_it(tmp_path: Path, kind: str) -> None:
    suite = tmp_path / "tests" / "suite"
    suite.mkdir(parents=True)
    test = suite / "test_contents.py"
    source = 'list(ROOT.glob("src/teatree/probes/**/*.py"))'
    if kind == "fixture":
        (suite / "conftest.py").write_text(f"def catalog():\n    return {source}\n")
        test.write_text("def test_catalog(catalog):\n    assert catalog\n")
    elif kind == "helper":
        (suite / "_catalog.py").write_text(f"def catalog():\n    return {source}\n")
        (suite / "_reader.py").write_text("from ._catalog import catalog\n")
        test.write_text("from tests.suite._reader import catalog\ndef test_contents():\n    assert catalog()\n")
    else:
        test.write_text(f"def test_contents():\n    assert {source}\n")
    (tmp_path / "tests/test_unrelated.py").write_text("def test_unrelated():\n    assert True\n")
    changed = ChangedSet(entries=(ChangeEntry(status="M", path="src/teatree/probes/memory.py"),), base_ref="main")
    keep = build_force_keep(tmp_path, merge_request_verdict(changed, surface=SurfaceSelection()))
    assert keep.keeps("tests/suite/test_contents.py", None)
    assert not keep.keeps("tests/test_unrelated.py", None)


def test_an_unrelated_import_of_a_directory_readers_helper_keeps_the_suite_scoped(tmp_path: Path) -> None:
    suite = tmp_path / "tests"
    suite.mkdir()
    (suite / "_catalog.py").write_text(
        'SOURCES = ROOT / "src" / "teatree"\n'
        'def list_sources():\n    return list(SOURCES.rglob("*.py"))\n'
        'def fixture_label():\n    return "test fixture"\n'
    )
    (suite / "conftest.py").write_text("from tests._catalog import fixture_label\n")
    (suite / "test_reader.py").write_text("from tests._catalog import list_sources\n")
    (suite / "test_unrelated.py").write_text('REPO = "example/teatree"\n')
    changed = ChangedSet(entries=(ChangeEntry(status="M", path="src/teatree/probes/sample.py"),), base_ref="main")
    keep = build_force_keep(tmp_path, merge_request_verdict(changed, surface=SurfaceSelection()))
    assert keep.keeps("tests/test_reader.py", None)
    assert not keep.keeps("tests/test_unrelated.py", None)


def test_a_file_reader_keeps_the_stronger_selection_from_its_source_mirror(tmp_path: Path) -> None:
    reader = tmp_path / "tests" / "test_sample.py"
    reader.parent.mkdir()
    reader.write_text('SOURCE = ROOT / "src/teatree/probes/sample.py"\nDOC = ROOT / "docs/sample.py.md"\n')
    changed = ChangedSet(
        entries=(
            ChangeEntry(status="M", path="src/teatree/probes/sample.py"),
            ChangeEntry(status="M", path="docs/sample.py.md"),
        ),
        base_ref="main",
    )
    verdict = merge_request_verdict(changed, surface=SurfaceSelection())
    keep = build_force_keep(tmp_path, verdict, mirror_lookup=lambda _module: "tests/test_sample.py")
    assert keep.keeps("tests/test_sample.py", "marked-scenario")


def test_data_loaded_at_import_time_keeps_every_importer_of_that_helper(tmp_path: Path) -> None:
    suite = tmp_path / "tests"
    suite.mkdir()
    (suite / "_catalog.py").write_text(
        'RECORDS = (ROOT / "src/teatree/probes/sample.py").read_text()\ndef label():\n    return "probe"\n'
    )
    (suite / "test_label.py").write_text("from tests._catalog import label\n")
    changed = ChangedSet(entries=(ChangeEntry(status="M", path="src/teatree/probes/sample.py"),), base_ref="main")
    keep = build_force_keep(tmp_path, merge_request_verdict(changed, surface=SurfaceSelection()))
    assert keep.keeps("tests/test_label.py", None)
