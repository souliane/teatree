"""The acceptance measurement of the writer rules: six rows, and anything but ok on one of them stops the merge."""

import os
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command

from teatree.box_probe.box_probe_rows import State
from teatree.deploy_layout import PRIV_BIN_NAME
from teatree.forge_writer.probe import boundary, push_reach
from tests.teatree_forge_writer.test_forge_writer_probe_writer_rules import FOUR, WriterRulesCase

FIVE = [*FOUR, push_reach.PUSH_REACH_CHECK]
NO_WRAPPER = "/usr/bin"


def _process(table: Path, *, pid: str, path: str, extra: dict[str, str]) -> None:
    folder = table / pid
    folder.mkdir()
    environment = {"PATH": path, "HOME": "/nonexistent", **extra}
    (folder / "environ").write_bytes("\0".join(f"{name}={value}" for name, value in environment.items()).encode())
    (folder / "status").write_text(f"Uid:\t{os.getuid() + 1}\t0\t0\t0\n", encoding="utf-8")
    (folder / "comm").write_text("worker\n", encoding="utf-8")


class MeasuredCase(WriterRulesCase):
    def setUp(self) -> None:
        super().setUp()
        self.table = Path(self.enterContext(TemporaryDirectory()))
        wrapper = Path(self.enterContext(TemporaryDirectory())) / PRIV_BIN_NAME
        wrapper.mkdir()
        (wrapper / "git").write_text("#!/bin/sh\n", encoding="utf-8")
        (wrapper / "git").chmod(0o755)
        _process(self.table, pid="7", path=f"{wrapper}{os.pathsep}/usr/bin", extra={"FACTORY_GITLAB_PUSH_TOKEN": "x"})
        self.enterContext(patch.object(push_reach, "PROCESS_TABLE", self.table))

    def measure(self) -> tuple[int, str]:
        out = StringIO()
        with self.writer():
            try:
                call_command("forge_writer", "measure", stdout=out)
            except SystemExit as stopped:
                return int(stopped.code or 0), out.getvalue()
        return 0, out.getvalue()


class TestTheMeasurementRows(MeasuredCase):
    def test_it_is_the_four_writer_rules_rows_and_the_push_reach_row_in_that_order_all_ok(self) -> None:
        rows = self.rows(boundary.measurement_rows)

        assert list(rows) == FIVE
        assert {row.state for row in rows.values()} == {State.OK}

    def test_a_process_that_reads_the_push_credential_without_the_wrapper_is_red(self) -> None:
        _process(self.table, pid="8", path=NO_WRAPPER, extra={"FACTORY_GITLAB_PUSH_TOKEN": "x"})

        row = self.rows(boundary.measurement_rows)[push_reach.PUSH_REACH_CHECK]

        assert row.state is State.RED
        assert "8 (worker)" in row.detail

    def test_a_venue_without_a_writer_answers_every_writer_rules_row_with_a_warning_and_not_with_nothing(self) -> None:
        with patch.dict(os.environ, {"FACTORY_FORGE_WRITER_SOCKET": ""}):
            rows = {row.check: row for row in boundary.measurement_rows()}

        assert list(rows) == FIVE
        assert {check: rows[check].state for check in FOUR} == dict.fromkeys(FOUR, State.WARN)
        assert rows[push_reach.PUSH_REACH_CHECK].state is State.OK


class TestTheMeasurementCommand(MeasuredCase):
    def test_it_exits_zero_and_prints_six_ok_rows_when_every_row_is_ok(self) -> None:
        code, printed = self.measure()

        assert code == 0
        assert [line.split("\t")[0] for line in printed.splitlines()] == FIVE

    def test_it_exits_one_for_a_red_row(self) -> None:
        _process(self.table, pid="8", path=NO_WRAPPER, extra={"FACTORY_GITLAB_PUSH_TOKEN": "x"})

        code, printed = self.measure()

        assert code == 1
        assert "forge-writer:push-reach\tred" in printed

    def test_it_exits_one_for_an_unreadable_answer_too(self) -> None:
        self.projects[next(iter(self.projects))].answers = False

        code, printed = self.measure()

        assert code == 1
        assert "\twarn\t" in printed
