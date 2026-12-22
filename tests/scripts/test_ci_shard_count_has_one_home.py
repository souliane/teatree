"""The core shard count lives in one place: every shard runner and the CI matrix read it from there."""

import json
import re
import runpy
import subprocess
import sys

import pytest

from scripts.ci.assign_shards import main as assign_main
from tests._ci_workflows import REPO_ROOT

HOME = REPO_ROOT / "scripts/ci/core_shards.py"
HOME_NAMES = runpy.run_path(str(HOME))
CORE_SHARDS = HOME_NAMES["CORE_SHARDS"]
SCANNED = ("dev", "scripts/ci", ".github")
TEXT_SUFFIXES = frozenset({".sh", ".py", ".yml", ".yaml", ".toml", ".md", ""})
HAND_COUNT = re.compile(
    r"--splits[ =]+\d|SPLITS=\d|CORE_SHARDS\s*=\s*\d|\{1\.\.\d+\}|\b\d+-(?:shard|way)\b|group of \d+"
    r"|\b(?:twelfth|twentieth)\b",
    re.IGNORECASE,
)


def _hand_counts() -> set[str]:
    return {
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for root in SCANNED
        if (REPO_ROOT / root).is_dir()
        for path in sorted((REPO_ROOT / root).rglob("*"))
        if path.is_file() and path.suffix in TEXT_SUFFIXES and path != HOME and "__pycache__" not in path.parts
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1)
        if HAND_COUNT.search(line)
    }


def test_no_runner_or_workflow_spells_a_shard_count_of_its_own() -> None:
    assert _hand_counts() == set()


@pytest.mark.parametrize(
    "line", ["SPLITS=20", "--splits 12 --group 1", "for group in {1..12}; do", "the 12-shard run", "a TWENTIETH of"]
)
def test_the_pattern_finds_a_hand_written_count(line: str) -> None:
    assert HAND_COUNT.search(line)


@pytest.mark.parametrize("line", ['--splits "$SPLITS" --group "$GROUP"', "shard 3", "--splits <N>"])
def test_the_pattern_spares_a_count_read_from_its_home(line: str) -> None:
    assert not HAND_COUNT.search(line)


def test_the_home_prints_the_count_the_runners_read() -> None:
    printed = subprocess.run([sys.executable, str(HOME), "shards"], capture_output=True, text=True, check=True)

    assert printed.stdout == f"{CORE_SHARDS}\n"


def test_the_matrix_holds_one_group_per_shard(capsys: pytest.CaptureFixture[str]) -> None:
    assert assign_main(["--splits", str(CORE_SHARDS), "--matrix"]) == 0

    assert json.loads(capsys.readouterr().out) == {"group": list(range(1, CORE_SHARDS + 1))}


def test_a_matrix_of_no_shard_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert assign_main(["--splits", "0", "--matrix"]) == 2

    assert "holds no group" in capsys.readouterr().err


def test_the_runners_call_the_home() -> None:
    calls = [
        script
        for script in ("ci-shard.sh", "test-affected.sh")
        if "scripts/ci/core_shards.py shards" in (REPO_ROOT / "dev" / script).read_text(encoding="utf-8")
    ]

    assert calls == ["ci-shard.sh", "test-affected.sh"]
