"""What a deployment sets or bakes in speaks of runs, never of slots or seats: agent runs are pods."""

import re
from pathlib import Path

import pytest

from teatree import deploy_roles
from teatree.agent_sandbox import client, demand, job_placement, kube_api, placement, run_boot, run_directories, runner
from teatree.deploy_layout import DEPLOY_DIR
from teatree.deploy_roles import Role
from teatree.setting_prefix import RETIRED_PREFIX
from tests._ci_workflows import tracked_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("src", "tests", "deploy", "docs", "skills", "dev", "scripts", "hooks", "evals")
SCANNED_FILES = (
    "docs/BLUEPRINT.md",
    "AGENTS.md",
    "README.md",
    "tach.toml",
    "pyproject.toml",
    ".pre-commit-config.yaml",
)
TEXT_SUFFIXES = frozenset({".py", ".md", ".toml", ".yaml", ".yml", ".json", ".jsonl", ".sh", ".txt", ".cfg", ""})
RETIRED_SETTING = re.compile(r"\bFACTORY_[A-Z0-9_]*(?:SLOT|SEAT)")
#: A setting or environment name on the retired prefix; a name joined into a longer identifier is not one.
RETIRED_PREFIX_NAME = re.compile(rf"(?<![A-Za-z0-9_]){RETIRED_PREFIX}[A-Z0-9][A-Za-z0-9_]*")
#: Module constants that name the project itself, never a setting.
PROJECT_CONSTANTS = frozenset(
    {
        f"{RETIRED_PREFIX}APP_PREFIX",
        f"{RETIRED_PREFIX}MCP_SERVER_NAME",
        f"{RETIRED_PREFIX}MCP_SERVERS",
        f"{RETIRED_PREFIX}REPOSITORY",
        f"{RETIRED_PREFIX}TABLE",
    }
)
WORDS = re.compile(r"slot|seat", re.IGNORECASE)
BAKED_IN = (
    demand.RUN_SOCKETS_DIR_SETTING,
    demand.DEFAULT_RUN_SOCKETS_DIR,
    demand.LARGE_PHASES_SETTING,
    runner.RUNNER_DIR_SETTING,
    runner.DEFAULT_RUNNER_DIR,
    runner.RUN_NAME_SETTING,
    client.WAIT_SETTING,
    placement.LEASE_SETTING,
    placement.LEASE_PREFIX,
    placement.INSTANCE_SETTING,
    job_placement.RUN_LABEL,
    job_placement.LEASE_LABEL,
    job_placement.LEASE_OWNER_ANNOTATION,
    job_placement.INSTANCE_LABEL,
    kube_api.TEMPLATE_NAME,
    run_directories.RUN_NAME_PREFIX,
    deploy_roles.ROLE_SETTING,
    run_boot.__name__,
    run_directories.__name__,
    deploy_roles.__name__,
)


def _text_files(roots: tuple[str, ...], files: tuple[str, ...] = ()) -> list[Path]:
    found = [REPO_ROOT / name for name in files if (REPO_ROOT / name).is_file()]
    for root in roots:
        if (REPO_ROOT / root).is_dir():
            found += [
                path
                for path in (REPO_ROOT / root).rglob("*")
                if path.is_file() and path.suffix in TEXT_SUFFIXES and "__pycache__" not in path.parts
            ]
    return sorted(found)


def _lines_matching(pattern: re.Pattern[str], paths: list[Path]) -> set[str]:
    return {
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for path in paths
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1)
        if pattern.search(line)
    }


def test_no_file_names_a_factory_setting_after_a_slot_or_a_seat() -> None:
    assert _lines_matching(RETIRED_SETTING, _text_files(SCANNED, SCANNED_FILES)) == set()


def test_no_tracked_file_names_a_setting_on_the_retired_prefix() -> None:
    named = {
        f"{relative}:{number} {hit.group(0)}"
        for relative in tracked_files()
        if (REPO_ROOT / relative).is_file()
        for number, line in enumerate(
            (REPO_ROOT / relative).read_text(encoding="utf-8", errors="ignore").splitlines(), start=1
        )
        for hit in RETIRED_PREFIX_NAME.finditer(line)
        if hit.group(0) not in PROJECT_CONSTANTS
    }

    assert named == set()


def test_run_counts_come_from_admission_without_a_deployment_override() -> None:
    fixed_counts = re.compile(r"\bFACTORY_(?:AGENT|JOB|LARGE)_MAX_RUNS\b")
    assert (
        _lines_matching(fixed_counts, _text_files(("src", "deploy", "docs", "skills"), ("docs/BLUEPRINT.md",))) == set()
    )


def test_no_deploy_file_says_slot_or_seat() -> None:
    assert _lines_matching(WORDS, _text_files((DEPLOY_DIR,))) == set()


@pytest.mark.parametrize("name", [*BAKED_IN, *Role])
def test_a_name_a_deployment_bakes_in_says_neither_slot_nor_seat(name: str) -> None:
    assert not WORDS.search(name)


@pytest.mark.parametrize(
    "line", ["env: FACTORY_AGENT_" + "SLOT_COUNT", "FACTORY_" + "SEATS_DIR=/x", "FACTORY_AGENT_" + "SEAT"]
)
def test_the_pattern_finds_a_setting_named_after_a_slot_or_a_seat(line: str) -> None:
    assert RETIRED_SETTING.search(line)


@pytest.mark.parametrize("line", ["FACTORY_AGENT_MAX_RUNS", "FACTORY_AGENT_RUNNER_DIR", "T3_MASTER_" + "SLOT"])
def test_the_pattern_spares_other_names(line: str) -> None:
    assert not RETIRED_SETTING.search(line)
