"""The doctor's reading of the recorded shard durations — a blind split."""

from pathlib import Path
from unittest.mock import patch

from teatree.cli.doctor.app import run_doctor_checks
from teatree.cli.doctor.checks_test_durations import check_test_durations_coverage
from teatree.quality.durations_coverage import DurationsCoverage
from teatree.quality.durations_file import DURATIONS_PATH, DurationsUnreadableError


def _measured(coverage: DurationsCoverage | None):
    return patch(
        "teatree.quality.durations_coverage.measure_durations_coverage",
        return_value=coverage,
    )


def _repo_found(tmp_path: Path):
    return patch("teatree.cli.doctor.service.DoctorService.find_teatree_repo", return_value=tmp_path)


class TestTestDurationsDoctorCheck:
    def test_healthy_coverage_is_ok(self, capsys, tmp_path: Path) -> None:
        with _repo_found(tmp_path), _measured(DurationsCoverage(covered_files=99, test_files=100, orphan_keys=0)):
            assert check_test_durations_coverage() is True
        assert "OK" in capsys.readouterr().out

    def test_blind_split_warns_and_names_the_file_to_re_record(self, capsys, tmp_path: Path) -> None:
        """Reported at every session start, but never a FAIL — see the check's own docstring.

        A FAIL is consumed by the watchdog, which DMs the owner every
        non-deploy-sensitive FAIL line on a 300s cadence, re-keyed daily. Staleness
        stands until a refresh PR is merged, so a FAIL here is a standing nightly page
        for something no actor caused. The numbers and the remedy still print.
        """
        with _repo_found(tmp_path), _measured(DurationsCoverage(covered_files=246, test_files=2207, orphan_keys=73)):
            assert check_test_durations_coverage() is True
        out = capsys.readouterr().out
        assert "WARN" in out
        assert "FAIL" not in out
        assert "11.1%" in out
        assert "73 recorded key(s) name a deleted file" in out
        assert f"Re-record `{DURATIONS_PATH.as_posix()}`" in out

    def test_no_checkout_is_silent_never_a_verdict(self, capsys, tmp_path: Path) -> None:
        with _repo_found(tmp_path), _measured(None):
            assert check_test_durations_coverage() is True
        assert capsys.readouterr().out == ""

    def test_no_repo_resolved_is_silent(self, capsys) -> None:
        with patch("teatree.cli.doctor.service.DoctorService.find_teatree_repo", return_value=None):
            assert check_test_durations_coverage() is True
        assert capsys.readouterr().out == ""

    def test_the_aggregate_actually_calls_it(self) -> None:
        """A check nothing invokes is a check that reports nothing."""
        assert "check_test_durations_coverage" in run_doctor_checks.__code__.co_names

    def test_a_non_utf8_durations_file_is_reported_not_a_crash(self, capsys, tmp_path: Path) -> None:
        """The real file, not a stubbed measurement: an unwrapped read error took down the whole run."""
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_a.py").write_text("def test_a() -> None:\n    pass\n", encoding="utf-8")
        (tmp_path / DURATIONS_PATH).parent.mkdir()
        (tmp_path / DURATIONS_PATH).write_bytes(b'\xff\xfe{"a": 1}')

        with _repo_found(tmp_path):
            assert check_test_durations_coverage() is False

        out = capsys.readouterr().out
        assert "FAIL  Test-shard durations:" in out
        assert "could not be read as durations JSON" in out

    def test_unreadable_durations_file_fails_loud_never_silent(self, capsys, tmp_path: Path) -> None:
        with (
            _repo_found(tmp_path),
            patch(
                "teatree.quality.durations_coverage.measure_durations_coverage",
                side_effect=DurationsUnreadableError("boom"),
            ),
        ):
            assert check_test_durations_coverage() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "boom" in out
