"""Tests for teatree.utils.django_db — full import orchestration.

Split verbatim from the former monolithic ``tests/test_django_db.py``.
No behavior change.
"""

from pathlib import Path
from subprocess import CompletedProcess

import pytest

from teatree.utils.django_db import DjangoDbImportConfig, DjangoDbImporter, django_db_import
from teatree.utils.django_db import dslr as dslr_mod
from teatree.utils.django_db import importer as importer_mod
from teatree.utils.django_db.migrate import _MigrateResult

from ._shared import _make_cfg, _make_importer


class TestDjangoDbImport:
    def test_succeeds_via_dslr(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: ["/bin/dslr"])
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: ["20260101_dev-acme"])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: True)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg) is True

    def test_falls_through_to_local_dump(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: True)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg, slow_import=True) is True

    def test_blocks_fallback_without_slow_import(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Non-DSLR fallbacks require --slow-import."""
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: True)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg) is False

    def test_falls_through_to_remote_fetch_then_local(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        local_calls: list[int] = []
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)

        def local_dump(_self):
            local_calls.append(1)
            return len(local_calls) == 2  # fail first, succeed after remote fetch

        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", local_dump)
        monkeypatch.setattr(DjangoDbImporter, "_try_fetch_remote_dump", lambda self: True)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg, slow_import=True, allow_remote_dump=True) is True
        assert len(local_calls) == 2  # called twice: before and after remote fetch

    def test_skips_remote_when_not_allowed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        remote_called: list[int] = []
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_fetch_remote_dump", lambda self: remote_called.append(1) or True)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_ci_dump", lambda self: True)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg, slow_import=True, allow_remote_dump=False) is True
        assert remote_called == []

    def test_falls_through_to_ci(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_fetch_remote_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_ci_dump", lambda self: True)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg, slow_import=True) is True

    def test_fails_when_all_strategies_fail(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_fetch_remote_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_ci_dump", lambda self: False)
        cfg = _make_cfg(tmp_path)
        assert django_db_import(cfg, slow_import=True) is False

    def test_failure_message_with_remote_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_fetch_remote_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_ci_dump", lambda self: False)
        cfg = _make_cfg(tmp_path, remote_db_url="postgres://u:p@host/db")
        django_db_import(cfg, slow_import=True)
        # The hint must reference the actually-valid CLI flag (--fresh-dump),
        # not the internal `slow_import` keyword.
        assert "--fresh-dump" in capsys.readouterr().out

    def test_failure_message_without_remote_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: [])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_fetch_remote_dump", lambda self: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_ci_dump", lambda self: False)
        cfg = _make_cfg(tmp_path)
        django_db_import(cfg, slow_import=True)
        assert "Configure remote_db_url" in capsys.readouterr().out

    def test_skip_dslr_restores_no_snapshot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        restored: list[list[str]] = []
        monkeypatch.setattr(dslr_mod, "find_dslr_cmd", lambda *a, **kw: ["/bin/dslr"])
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [])
        monkeypatch.setattr(
            DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: restored.append(snapshots)
        )
        cfg = _make_cfg(tmp_path)
        django_db_import(cfg, skip_dslr=True)
        assert restored == []

    def test_no_snapshot_tool_skips_dslr_setup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_dslr", lambda self, snapshots: False)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: True)
        cfg = DjangoDbImportConfig(
            ref_db_name="dev-acme",
            ticket_db_name="wt_42_acme",
            main_repo_path=str(tmp_path),
            dump_dir=str(tmp_path / ".data"),
            dump_glob="*.pgsql",
            ci_dump_glob="*.sql.gz",
            snapshot_tool="",
        )
        assert django_db_import(cfg, slow_import=True) is True


class TestDumpRestoreWhileASnapshotExists:
    """A dump restore replays migrations for minutes; a snapshot of the same reference makes it needless."""

    SNAPSHOT = "20261215_dev-acme"

    @pytest.fixture
    def importer(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DjangoDbImporter:
        importer = _make_importer(tmp_path)
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [self.SNAPSHOT])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: True)
        return importer

    def test_skipping_the_snapshot_for_a_dump_is_refused_and_names_the_snapshot(
        self, importer: DjangoDbImporter
    ) -> None:
        assert importer.run(skip_dslr=True, slow_import=True) is False
        assert f"--dslr-snapshot {self.SNAPSHOT}" in importer.stderr.getvalue()

    def test_an_approved_fresh_dump_restores_the_dump_it_fetched_and_no_other(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        importer = _make_importer(tmp_path, remote_db_url="postgres://reader:pw@dev.example/dev-acme")
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [self.SNAPSHOT])
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: True)
        monkeypatch.setattr(importer_mod, "run_allowed_to_fail", _pg_dump_writing_its_file)
        monkeypatch.setattr(importer_mod, "validate_dump", lambda *a, **kw: True)
        restored: list[str] = []
        monkeypatch.setattr(
            DjangoDbImporter, "_restore_ref_and_copy", lambda self, dump, label: restored.append(dump) or True
        )

        assert importer.run(skip_dslr=True, slow_import=True, allow_remote_dump=True) is True
        assert [Path(dump).parent for dump in restored] == [tmp_path / ".data"]

    def test_an_approved_fresh_dump_that_fetched_nothing_restores_no_dump_past_the_snapshot(
        self, importer: DjangoDbImporter
    ) -> None:
        assert importer.run(skip_dslr=True, slow_import=True, allow_remote_dump=True) is False
        assert f"--dslr-snapshot {self.SNAPSHOT}" in importer.stderr.getvalue()

    def test_a_snapshot_list_that_fails_refuses_the_dump_and_names_why(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        importer = _make_importer(tmp_path)
        monkeypatch.setattr(DjangoDbImporter, "_try_restore_from_local_dump", lambda self: True)
        monkeypatch.setattr(
            dslr_mod.run, "run_allowed_to_fail", lambda *a, **k: CompletedProcess(a, 1, stdout="", stderr="server down")
        )

        assert importer.run(skip_dslr=True, slow_import=True) is False
        assert "server down" in importer.stderr.getvalue()

    def test_a_listed_snapshot_whose_restore_fails_lets_no_committed_dump_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        importer = _make_importer(tmp_path)
        _with_ci_dump(tmp_path)
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [self.SNAPSHOT])
        monkeypatch.setattr(dslr_mod, "restore_ref_from_dslr", lambda *a, **kw: (False, True, "server gone"))
        monkeypatch.setattr(importer_mod, "_ensure_ref_db", lambda *a: None)
        restored = _recording_restores(monkeypatch)

        assert importer.run(slow_import=True) is False
        assert restored == []
        assert f"--dslr-snapshot {self.SNAPSHOT}" in importer.stderr.getvalue()

    def test_a_snapshot_list_that_fails_lets_no_dump_through_even_when_the_snapshot_is_not_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        importer = _make_importer(tmp_path)
        _with_ci_dump(tmp_path)

        def run(argv: list[str], **_options: object) -> CompletedProcess[str]:
            if argv[-1] == "list":
                return CompletedProcess(argv, 1, stdout="", stderr="server down")
            return CompletedProcess(argv, 0, stdout="0", stderr="")

        monkeypatch.setattr(dslr_mod.run, "run_allowed_to_fail", run)
        monkeypatch.setattr(importer_mod, "run_allowed_to_fail", run)
        monkeypatch.setattr(importer_mod, "_ensure_ref_db", lambda *a: None)
        restored = _recording_restores(monkeypatch)

        assert importer.run(slow_import=True) is False
        assert restored == []
        assert "server down" in importer.stderr.getvalue()

    def test_a_dump_path_that_fails_restores_no_other_dump(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        importer = _make_importer(tmp_path, dump_path=str(tmp_path / "missing.pgsql"))
        _with_ci_dump(tmp_path)
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [])
        restored = _recording_restores(monkeypatch)

        assert importer.run(slow_import=True) is False
        assert restored == []

    def test_a_reference_with_no_snapshot_is_still_restored_from_a_dump(
        self, importer: DjangoDbImporter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [])
        assert importer.run(skip_dslr=True, slow_import=True) is True


class TestAReferenceWithNoSnapshotAndNoDump:
    def test_is_refused_naming_what_is_missing_and_never_migrated_from_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        importer = _make_importer(tmp_path, ci_dump_glob="")
        (tmp_path / "manage.py").touch()
        done: list[str] = []
        monkeypatch.setattr(dslr_mod, "find_dslr_snapshots", lambda *a, **kw: [])
        monkeypatch.setattr(importer_mod, "_ensure_ref_db", lambda *a: None)
        monkeypatch.setattr(DjangoDbImporter, "_reference_db_table_count", lambda self: 0)
        monkeypatch.setattr(
            DjangoDbImporter, "_migrate_reference_db", lambda self: done.append("migrate") or _MigrateResult.APPLIED
        )
        monkeypatch.setattr(DjangoDbImporter, "_take_dslr_snapshot", lambda self: done.append("snapshot"))
        monkeypatch.setattr(DjangoDbImporter, "_copy_ref_to_ticket", lambda self: done.append("copy") or True)

        assert importer.run(slow_import=True) is False
        assert done == []
        said = importer.stdout.getvalue()
        assert "No DSLR snapshot" in said
        assert "declares no ci_dump_glob" in said


def _with_ci_dump(root: Path) -> Path:
    dump = root / "db" / "seed.sql.gz"
    dump.parent.mkdir(parents=True, exist_ok=True)
    dump.write_bytes(b"dump")
    return dump


def _recording_restores(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    restored: list[str] = []
    monkeypatch.setattr(
        DjangoDbImporter, "_restore_ref_and_copy", lambda self, dump, label: restored.append(label) or True
    )
    return restored


def _pg_dump_writing_its_file(argv: list[str], **_options: object) -> CompletedProcess[str]:
    Path(argv[argv.index("-f") + 1]).write_bytes(b"dump")
    return CompletedProcess(argv, 0, stdout="", stderr="")
