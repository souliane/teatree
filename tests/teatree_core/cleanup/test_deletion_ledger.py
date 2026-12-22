"""The deletion ledger appends one line per deletion under the teatree data directory."""

import json
from pathlib import Path

from teatree.core.cleanup.deletion_ledger import ledger_path, ledger_writable, read_ledger, record_deletion


class TestDeletionLedger:
    def test_each_deletion_appends_one_line_with_every_field(self) -> None:
        record_deletion("/data/a", size_bytes=10, verdict="LANDED", evidence="proof-a", source="test")
        record_deletion("/data/b", size_bytes=20, verdict="EXPIRED", evidence="proof-b", source="test")

        lines = ledger_path().read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert set(json.loads(lines[0])) == {"path", "size_bytes", "verdict", "evidence", "source", "at"}
        assert [(row.path, row.size_bytes, row.verdict) for row in read_ledger()] == [
            ("/data/a", 10, "LANDED"),
            ("/data/b", 20, "EXPIRED"),
        ]

    def test_the_last_lines_can_be_read_alone_and_a_broken_line_is_skipped(self) -> None:
        record_deletion("/data/a", size_bytes=1, verdict="LANDED", evidence="", source="test")
        with ledger_path().open("a", encoding="utf-8") as handle:
            handle.write("not json\n")
        record_deletion("/data/b", size_bytes=2, verdict="LANDED", evidence="", source="test")

        assert [row.path for row in read_ledger(limit=1)] == ["/data/b"]
        assert len(read_ledger()) == 2

    def test_an_empty_ledger_reads_as_no_deletions_and_is_writable(self) -> None:
        assert read_ledger() == []
        assert ledger_writable() is True

    def test_a_ledger_whose_directory_cannot_be_created_is_not_writable(self, monkeypatch, tmp_path: Path) -> None:
        blocker = tmp_path / "a-file"
        blocker.write_text("", encoding="utf-8")
        monkeypatch.setenv("T3_DATA_DIR", str(blocker / "below-a-file"))

        assert ledger_writable() is False
