"""The core suite (tests/) runs in the CI workflow, in shards, and the combiner judges it once."""

import json
import re
import runpy
import subprocess
import sys
import tomllib

import pytest

from teatree.quality.durations_file import DURATIONS_PATH, read_durations
from tests._ci_workflows import (
    DAILY,
    DISPATCH,
    DOCS_PULL_REQUEST,
    KINDS,
    MAIN,
    PULL_REQUEST,
    PYTEST_BASETEMP_BUDGET,
    REPO_ROOT,
    WEEKLY,
    created_jobs,
    dockerfile_copy_sources,
    job_text,
    jobs,
    load_workflow,
    needs,
    run_text,
    steps,
)

_ASSIGNER = REPO_ROOT / "scripts/ci/assign_shards.py"
_SHARD_HOME = runpy.run_path(str(REPO_ROOT / "scripts/ci/core_shards.py"))
_SHARDS = _SHARD_HOME["CORE_SHARDS"]
_SHARD_JOB = _SHARD_HOME["CORE_SUITE"]
_MAP_CHECK_TEST = "tests/eval_replay/test_check_surface_map.py"
_TEST_IMAGE_DOCKERFILE = "dev/Dockerfile.test"


def _workflow() -> dict:
    return load_workflow()


def _job(name: str) -> dict:
    return jobs(_workflow())[name]


def _step_running(name: str, needle: str) -> dict:
    return next(step for step in steps(_job(name)) if needle in str(step.get("run", "")))


def test_the_shard_matrix_is_read_from_the_shard_counts_one_home() -> None:
    preflight = run_text(_job("preflight"))

    assert _job(_SHARD_JOB)["strategy"]["matrix"] == "${{ fromJSON(needs.preflight.outputs.matrix) }}"
    assert 'shards="$(uv run python scripts/ci/core_shards.py shards)"' in preflight
    assert 'assign_shards.py --splits "$shards" --matrix' in preflight


def test_the_matrix_the_preflight_prints_holds_one_group_per_shard() -> None:
    printed = subprocess.run(
        [sys.executable, str(_ASSIGNER), "--splits", str(_SHARDS), "--matrix"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(printed.stdout) == {"group": list(range(1, _SHARDS + 1))}


def test_the_core_suite_runs_on_pull_requests_main_the_weekly_schedule_and_by_hand_but_not_daily() -> None:
    running = {kind for kind in KINDS if _SHARD_JOB in created_jobs(_workflow(), kind)}

    assert running == {PULL_REQUEST, MAIN, WEEKLY, DISPATCH}


def test_a_documents_only_pull_request_runs_the_document_readers_and_the_stand_in_instead() -> None:
    created = created_jobs(_workflow(), DOCS_PULL_REQUEST)
    readers = job_text(_job("docs-readers"))

    assert {"docs-readers", "test-shim"} <= created
    assert not {_SHARD_JOB, "test"} & created
    assert "python3 scripts/ci/docs_reading_tests.py tests > docs-readers.txt" in readers
    assert '"${files[@]}"' in readers


@pytest.mark.parametrize("result", ["success", "failure", "skipped", "cancelled", ""])
def test_documents_only_required_check_waits_for_the_readers_verdict(result: str) -> None:
    shim = _job("test-shim")
    assert {"docs-readers", "preflight"} == set(needs(shim))
    assert "always()" in shim["if"]
    (guard,) = steps(shim)
    assert guard["env"] == {"READERS": "${{ needs.docs-readers.result }}"}
    done = subprocess.run(["/bin/sh", "-ec", guard["run"]], env={"READERS": result}, check=False)
    assert (done.returncode == 0) is (result == "success")


def test_every_run_but_the_daily_one_reports_the_required_context_from_exactly_one_job() -> None:
    reporting = {name for name, job in jobs(_workflow()).items() if job.get("name", name) == "test"}

    assert {name: _job(name)["strategy"]["matrix"] for name in reporting} == {
        name: {"python-version": ["3.13"]} for name in ("test", "test-shim")
    }
    assert {kind: reporting & created_jobs(_workflow(), kind) for kind in KINDS} == {
        PULL_REQUEST: {"test"},
        DOCS_PULL_REQUEST: {"test-shim"},
        MAIN: {"test"},
        DAILY: set(),
        WEEKLY: {"test"},
        DISPATCH: {"test"},
    }


def test_a_core_shard_runs_through_one_script_that_replaces_no_worker() -> None:
    shard_runner = "scripts/ci/core-shard.sh"
    script = (REPO_ROOT / shard_runner).read_text(encoding="utf-8")

    assert f"bash {shard_runner}" in run_text(_job(_SHARD_JOB))
    assert "-n 4 --dist loadfile --max-worker-restart=0" in script


def test_a_red_shard_or_scan_fails_the_required_combiner() -> None:
    combiner = _job("test")
    guard = steps(combiner)[0]

    assert {_SHARD_JOB, "jscpd-scan"} <= set(needs(combiner))
    assert guard["env"] == {
        "PREFLIGHT": "${{ needs.preflight.result }}",
        "SHARDS": "${{ needs.pytest-core.result }}",
        "JSCPD": "${{ needs.jscpd-scan.result }}",
    }
    assert 'if [ "$SHARDS" != success ] || [ "$JSCPD" != success ]; then' in guard["run"]
    judged = (_SHARD_JOB, "test", "jscpd-scan", "build-image")
    assert not any("continue-on-error" in _job(name) for name in judged)


def test_a_shard_measures_coverage_without_a_floor_and_the_combiner_holds_the_one_in_pyproject() -> None:
    shard, combiner = job_text(_job(_SHARD_JOB)), job_text(_job("test"))
    coverage = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["coverage"]

    assert "--cov --cov-branch --cov-report= --cov-fail-under=0" in shard
    assert "uv run coverage report --skip-covered" in combiner
    assert "fail-under" not in combiner
    assert coverage["report"]["fail_under"] == 93
    assert coverage["run"]["branch"] is True
    assert coverage["run"]["source"] == ["src/teatree"]


def test_the_combiner_refuses_a_partial_run_before_it_combines() -> None:
    combiner = run_text(_job("test"))

    complete = combiner.index(
        "core_shards.py complete --reports core-shard/report.*.xml --coverage core-shard/coverage.*"
    )
    assert complete < combiner.index("uv run coverage combine core-shard/coverage.*")
    assert "uv run t3 ci coverage" in combiner


def test_every_shard_runs_the_whole_files_the_assigner_deals_its_group() -> None:
    shard = job_text(_job(_SHARD_JOB))

    assert 'bash dev/ci-shard.sh "$group" -n 4 --dist loadfile' in shard
    assert 'assign_shards.py --splits "${SPLITS}" --group "${GROUP}"' in shard
    assert "-p no:tach" in shard


def test_each_shard_gets_a_basetemp_of_its_own_short_enough_for_the_test_sockets() -> None:
    shard = run_text(_job(_SHARD_JOB))

    assert '--basetemp="/tmp/t3b-$GROUP"' in shard
    assert len(f"/tmp/t3b-{_SHARDS}") <= PYTEST_BASETEMP_BUDGET


def test_a_shard_keeps_its_report_and_coverage_even_when_it_is_red() -> None:
    upload = next(step for step in steps(_job(_SHARD_JOB)) if "upload-artifact" in step.get("uses", ""))

    assert upload["if"] == "${{ !cancelled() }}"
    assert (upload["with"]["name"], upload["with"]["path"]) == ("core-shard-${{ matrix.group }}", "core-shard/")


def test_the_shards_check_out_the_history_the_tests_comparing_with_main_need() -> None:
    checkout = steps(_job(_SHARD_JOB))[0]

    assert checkout["with"]["fetch-depth"] == 0


def test_the_test_image_tag_changes_with_its_dockerfile_and_every_file_it_copies() -> None:
    key = next(step for step in steps(_job("build-image")) if step.get("id") == "meta")["env"]["KEY"]
    hashed = re.fullmatch(r"\$\{\{ hashFiles\((.*)\) \}\}", key)

    assert hashed is not None
    assert {_TEST_IMAGE_DOCKERFILE, *dockerfile_copy_sources(REPO_ROOT, [_TEST_IMAGE_DOCKERFILE])} <= set(
        re.findall(r"'([^']+)'", hashed[1])
    )


def test_every_docker_run_that_mounts_the_checkout_registers_it_as_the_primary_source_root() -> None:
    joined = re.sub(r"\\\n\s*", " ", "\n".join(run_text(job) for job in jobs(_workflow()).values()))
    mounting = [line for line in joined.splitlines() if "docker run" in line and '"$PWD":/app' in line]

    assert mounting
    assert [line for line in mounting if "-e FACTORY_CLONE_DIR=/app" not in line] == []


def test_the_durations_refresh_has_one_gate_the_preflight_decides() -> None:
    gated = {
        name
        for name, job in jobs(_workflow()).items()
        if "inputs.refresh_durations" in json.dumps(job) or "outputs.refresh" in json.dumps(job)
    }
    shard_store = _step_running(_SHARD_JOB, "core-shard.sh")["env"]["STORE"]

    assert gated == {"preflight", _SHARD_JOB, "refresh-durations"}
    assert "inputs.refresh_durations" not in json.dumps(
        {name: jobs(_workflow())[name] for name in gated - {"preflight"}}
    )
    assert shard_store.startswith("${{ needs.preflight.outputs.refresh == 'true' && format('--store-durations")
    assert "uv run python scripts/ci/durations_refresh.py core-shard/durations.*.json" in run_text(
        _job("refresh-durations")
    )


def _files_dealt_to(group: int) -> list[str]:
    done = subprocess.run(
        [sys.executable, str(_ASSIGNER), *("--splits", str(_SHARDS), "--group", str(group))],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.split()


def test_the_assigner_deals_every_test_file_to_exactly_one_shard() -> None:
    dealt = [name for group in range(1, _SHARDS + 1) for name in _files_dealt_to(group)]
    on_disk = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests").rglob("*.py")
        if "__pycache__" not in path.parts and path.name != "conftest.py"
    }

    assert len(dealt) == len(set(dealt))
    assert set(dealt) == on_disk


def test_no_job_replays_scenarios_outside_the_shards_and_the_map_check_runs_in_one() -> None:
    replaying_outside_the_shards = sorted(
        name
        for name, job in jobs(_workflow()).items()
        if name != _SHARD_JOB and any(token in job_text(job) for token in ("tests/eval_replay", "check_surface_map"))
    )
    shards_holding_the_map_check = [
        group for group in range(1, _SHARDS + 1) if _MAP_CHECK_TEST in _files_dealt_to(group)
    ]

    assert replaying_outside_the_shards == []
    assert len(shards_holding_the_map_check) == 1


def test_no_two_test_files_outside_a_package_share_a_basename_for_a_shard_to_collect_together() -> None:
    tests = REPO_ROOT / "tests"
    outside_a_package: dict[str, list[str]] = {}
    for path in tests.rglob("test_*.py"):
        if not (path.parent / "__init__.py").exists():
            outside_a_package.setdefault(path.name, []).append(path.relative_to(tests).as_posix())

    assert {name: files for name, files in outside_a_package.items() if len(files) > 1} == {}


def test_the_committed_durations_name_test_files_of_the_tree() -> None:
    recorded = read_durations(REPO_ROOT / DURATIONS_PATH)

    assert recorded
    assert all((REPO_ROOT / name).is_file() for name in recorded)


def test_the_module_health_ratchet_runs_for_every_pull_request_and_on_no_other_run() -> None:
    holders = {kind for kind in KINDS if "pr-gates" in created_jobs(_workflow(), kind)}

    assert 'check_module_health.py --from-ref "$base"' in job_text(_job("pr-gates"))
    assert holders == {PULL_REQUEST, DOCS_PULL_REQUEST}


def test_the_daily_schedule_runs_only_the_dependency_audit() -> None:
    assert created_jobs(_workflow(), DAILY) == {"preflight", "uv-audit"}
