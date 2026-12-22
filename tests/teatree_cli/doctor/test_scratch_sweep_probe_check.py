"""``_check_scratch_sweep_probe`` — the worker's scratch lane that reads as armed but cannot work.

A probe that cannot see the process table is the worst state to be in silently: the
lane refuses on every tick and reclaims nothing. Surfacing-only, like its tmpfs siblings.
"""

from pathlib import Path

import pytest

from teatree.cli.doctor.checks_resources import _check_scratch_sweep_probe
from tests._procfs import answering_pid


class TestScratchSweepProbeCheck:
    def test_warns_on_the_worker_when_the_probe_cannot_see_the_table(
        self, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FACTORY_ROLE", "worker")

        assert _check_scratch_sweep_probe(proc_root=tmp_path / "not-a-process-table") is True

        out = capsys.readouterr().out
        assert "WARN" in out
        assert "unsighted" in out

    def test_silent_outside_the_worker(self, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FACTORY_ROLE", raising=False)

        assert _check_scratch_sweep_probe(proc_root=tmp_path / "not-a-process-table") is True

        assert capsys.readouterr().out == ""

    def test_silent_when_the_probe_is_sighted(self, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FACTORY_ROLE", "worker")
        proc = tmp_path / "proc"
        proc.mkdir()
        answering_pid(proc, tmp_path / "held")

        assert _check_scratch_sweep_probe(proc_root=proc) is True

        assert capsys.readouterr().out == ""
