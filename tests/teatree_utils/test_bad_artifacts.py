"""Tests for teatree.utils.bad_artifacts — bad artifact cache."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from typer.testing import CliRunner

from teatree.cli.config_view import build_config_view
from teatree.cli.doctor.app import doctor_app
from teatree.utils import bad_artifacts as mod


@pytest.fixture(autouse=True)
def _isolate_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))


def test_importer_and_config_view_follow_current_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    monkeypatch.setenv("T3_DATA_DIR", str(first))
    mod.mark_bad("dslr:first")
    monkeypatch.setenv("T3_DATA_DIR", str(second))
    assert mod.list_bad() == []
    mod.mark_bad("dslr:second")
    report = next(item for item in build_config_view().derived if item["name"] == "bad_artifacts.json")
    assert report["path"] == str(second / "bad_artifacts.json")
    assert report["exists"] is True
    mod.clear_all()
    monkeypatch.setenv("T3_DATA_DIR", str(first))
    assert mod.list_bad() == ["dslr:first"]


def test_importing_the_runner_does_not_need_a_data_directory(tmp_path: Path) -> None:
    env = {**os.environ, "HOME": str(tmp_path), "XDG_DATA_HOME": "", "FACTORY_CLONE_DIR": "", "T3_DATA_DIR": ""}
    program = (
        "import sys; from pathlib import Path; from teatree import paths; "
        "paths.CODE_REPO_ROOT = Path(sys.argv[1]); from teatree.utils.django_db.runner import runner_prefix"
    )
    subprocess.run([sys.executable, "-c", program, str(tmp_path)], env=env, capture_output=True, text=True, check=True)


class TestMarkAndCheck:
    def test_mark_bad_and_check(self) -> None:
        assert mod.is_bad("/tmp/dump.pgsql") is False
        mod.mark_bad("/tmp/dump.pgsql")
        assert mod.is_bad("/tmp/dump.pgsql") is True

    def test_mark_idempotent(self) -> None:
        mod.mark_bad("/tmp/a.pgsql")
        mod.mark_bad("/tmp/a.pgsql")
        assert mod.list_bad().count("/tmp/a.pgsql") == 1

    def test_unmark(self) -> None:
        mod.mark_bad("/tmp/b.pgsql")
        mod.unmark("/tmp/b.pgsql")
        assert mod.is_bad("/tmp/b.pgsql") is False

    def test_unmark_nonexistent(self) -> None:
        assert mod.unmark("/tmp/nope.pgsql") is False

    def test_dslr_key(self) -> None:
        mod.mark_bad("dslr:20260326_dev-acme")
        assert mod.is_bad("dslr:20260326_dev-acme") is True
        assert mod.is_bad("dslr:20260320_dev-acme") is False


def test_doctor_can_list_unmark_and_clear_importer_quarantine() -> None:
    runner = CliRunner()
    mod.mark_bad("/tmp/broken.pgsql")
    mod.mark_bad("dslr:broken")

    listed = runner.invoke(doctor_app, ["bad-artifacts-list"])
    assert listed.exit_code == 0, listed.output
    assert "/tmp/broken.pgsql" in listed.output
    assert "dslr:broken" in listed.output

    unmarked = runner.invoke(doctor_app, ["bad-artifacts-unmark", "/tmp/broken.pgsql"])
    assert unmarked.exit_code == 0, unmarked.output
    assert mod.is_bad("/tmp/broken.pgsql") is False
    assert mod.is_bad("dslr:broken") is True

    absent = runner.invoke(doctor_app, ["bad-artifacts-unmark", "/tmp/never-marked.pgsql"])
    assert absent.exit_code != 0
    assert "was not marked" in absent.output

    cleared = runner.invoke(doctor_app, ["bad-artifacts-clear"])
    assert cleared.exit_code == 0, cleared.output
    assert mod.list_bad() == []


class TestListAndClear:
    def test_list_empty(self) -> None:
        assert mod.list_bad() == []

    def test_list_returns_all(self) -> None:
        mod.mark_bad("/tmp/a.pgsql")
        mod.mark_bad("dslr:snap1")
        assert len(mod.list_bad()) == 2

    def test_clear_all(self) -> None:
        mod.mark_bad("/tmp/a.pgsql")
        mod.clear_all()
        assert mod.list_bad() == []

    def test_clear_when_no_file(self) -> None:
        mod.clear_all()  # no error


class TestConcurrentMarks:
    def test_parallel_marks_all_survive(self) -> None:
        # Two importers marking different dumps at once: an unlocked read-modify-write
        # lets the later writer publish a list read before the earlier one landed.
        paths = [f"/tmp/dump-{n}.pgsql" for n in range(24)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(mod.mark_bad, paths))
        assert sorted(mod.list_bad()) == sorted(paths)

    def test_an_interrupted_publish_leaves_the_previous_ledger_readable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mod.mark_bad("/tmp/first.pgsql")

        def refuse_publish(_temporary: Path, _destination: Path) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr(Path, "replace", refuse_publish)
        with pytest.raises(OSError, match="disk full"):
            mod.mark_bad("/tmp/second.pgsql")
        assert mod.list_bad() == ["/tmp/first.pgsql"]


class TestCorruptCache:
    def test_handles_corrupt_json(self, tmp_path: Path) -> None:
        (tmp_path / "bad_artifacts.json").write_text("not json", encoding="utf-8")
        assert mod.list_bad() == []

    def test_handles_non_list_json(self, tmp_path: Path) -> None:
        (tmp_path / "bad_artifacts.json").write_text('{"key": "value"}', encoding="utf-8")
        assert mod.list_bad() == []


def test_a_malformed_entry_does_not_prevent_quarantining_a_new_snapshot(tmp_path: Path) -> None:
    (tmp_path / "bad_artifacts.json").write_text('["dslr:first", null, {"path": "invalid"}]')
    mod.mark_bad("dslr:next")
    assert mod.list_bad() == ["dslr:first", "dslr:next"]
