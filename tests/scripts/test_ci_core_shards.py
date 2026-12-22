"""The combiner refuses a run some core shard left out of."""

import runpy
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from coverage import CoverageData

from tests._ci_workflows import REPO_ROOT

_SCRIPT = REPO_ROOT / "scripts/ci/core_shards.py"
_HOME = runpy.run_path(str(_SCRIPT))
_SHARDS = _HOME["CORE_SHARDS"]
_MIN_TESTS = _HOME["MIN_CORE_TESTS"]


@pytest.fixture(
    params=[
        "<testsuites></testsuites>",
        "<testsuites><testsuite>",
        '<testsuite><testcase classname="mod" name="test_one"><skipped/></testcase></testsuite>',
    ],
    ids=["no-case", "cut-off", "all-skipped"],
)
def invalid_junit(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _junit(path: Path, ids: Sequence[str]) -> Path:
    cases = "".join(f'<testcase classname="mod" name="{name}"/>' for name in ids)
    path.write_text(f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>', "utf-8")
    return path


def _complete(shard_dir: Path, *, coverage: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            *(sys.executable, str(_SCRIPT), "complete"),
            *("--reports", *map(str, sorted(shard_dir.glob("report.*.xml")))),
            *(("--coverage", *map(str, sorted(shard_dir.glob("coverage.*")))) if coverage else ()),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def full_run(tmp_path: Path) -> Path:
    shard_dir = tmp_path / "core-shard"
    shard_dir.mkdir()
    per_shard = -(-_MIN_TESTS // _SHARDS)
    for group in range(1, _SHARDS + 1):
        ids = [f"test_{index}" for index in range(per_shard)]
        _junit(shard_dir / f"report.{group}.xml", ids)
        data = CoverageData(basename=str(shard_dir / f"coverage.{group}"))
        data.add_lines({"example.py": {group}})
        data.write()
    return shard_dir


class TestComplete:
    def test_every_shard_reporting_the_whole_suite_passes(self, full_run: Path) -> None:
        done = _complete(full_run)

        assert done.returncode == 0, done.stderr
        assert f"{_SHARDS} shards reported" in done.stdout

    def test_invalid_junit_cannot_satisfy_the_combiner(self, full_run: Path, invalid_junit: str) -> None:
        report = full_run / "report.1.xml"
        report.write_text(invalid_junit, encoding="utf-8")
        # The remaining shards reach the floor even without this report.
        per_shard = -(-_MIN_TESTS // _SHARDS)
        _junit(full_run / "report.2.xml", [f"two_{i}" for i in range(2 * per_shard)])

        done = _complete(full_run)
        assert done.returncode == 1
        assert f"unreadable junit report at {report}" in done.stderr

    @pytest.mark.parametrize("missing", ["report.1.xml", "coverage.1"], ids=["a-report", "a-coverage-file"])
    def test_a_shard_that_left_no_file_is_a_partial_run(self, full_run: Path, missing: str) -> None:
        (full_run / missing).unlink()

        done = _complete(full_run)

        assert done.returncode == 1
        assert "a partial run" in done.stderr

    @pytest.mark.parametrize(("missing", "extra"), [("report.1.xml", "report.99.xml"), ("coverage.1", "coverage.99")])
    def test_an_extra_file_cannot_stand_in_for_the_missing_shard(
        self, full_run: Path, missing: str, extra: str
    ) -> None:
        (full_run / missing).rename(full_run / extra)

        done = _complete(full_run)

        assert done.returncode == 1
        assert missing in done.stderr

    @pytest.mark.parametrize("body", [b"", b"invalid coverage data"])
    def test_every_shard_must_have_readable_coverage(self, full_run: Path, body: bytes) -> None:
        (full_run / "coverage.1").write_bytes(body)

        done = _complete(full_run)

        assert done.returncode == 1
        assert "coverage.1" in done.stderr

    def test_a_shard_without_tests_is_missing_even_when_the_others_reach_the_floor(self, full_run: Path) -> None:
        _junit(full_run / "report.1.xml", [])
        per_shard = -(-_MIN_TESTS // _SHARDS)
        _junit(full_run / "report.2.xml", [f"two_{i}" for i in range(2 * per_shard)])

        done = _complete(full_run)

        assert done.returncode == 1
        assert "report.1.xml" in done.stderr

    def test_a_directory_in_the_coverage_inputs_fails_before_combine(self, full_run: Path) -> None:
        (full_run / "coverage.extra").mkdir()

        done = _complete(full_run)

        assert done.returncode == 1
        assert "coverage.extra" in done.stderr

    @pytest.mark.parametrize("coverage", [True, False], ids=["with-coverage", "reports-only"])
    def test_too_few_tests_across_the_reports_is_a_partial_run(self, full_run: Path, *, coverage: bool) -> None:
        _junit(full_run / "report.1.xml", [])
        for group in range(2, _SHARDS + 1):
            _junit(full_run / f"report.{group}.xml", ["test_one"])

        done = _complete(full_run, coverage=coverage)

        assert done.returncode == 1
        assert f"at least {_MIN_TESTS} expected" in done.stderr

    def test_a_reports_only_run_reaching_the_floor_passes_without_coverage_files(self, full_run: Path) -> None:
        for coverage in full_run.glob("coverage.*"):
            coverage.unlink()

        done = _complete(full_run, coverage=False)

        assert done.returncode == 0, done.stderr
        assert f"{_SHARDS} shards reported" in done.stdout
