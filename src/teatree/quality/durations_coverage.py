"""How much of the test tree ``dev/test_durations.json`` actually knows about.

``scripts/ci/assign_shards.py`` does not skip a file it has no duration for — it weighs
it as the mean recorded file. So a durations file covering a fraction of the suite
produces a split that is *confidently* wrong: the twelve shards look balanced to the
algorithm while the slowest unrecorded files cluster wherever the packing happens to
put them.

Coverage is counted in FILES because the set of ``tests/**/test_*.py`` paths is a glob,
where a node-id count needs a full ``pytest --collect-only``, far too slow for a check
that runs on every session start.
"""

import dataclasses
from pathlib import Path

from teatree.quality.durations_file import DURATIONS_PATH, read_durations

# Set well below the ~100% a fresh recording reaches, so ordinary churn of new test files never fires it.
MIN_FILE_COVERAGE = 0.80

_TESTS_DIR = "tests"


@dataclasses.dataclass(frozen=True)
class DurationsCoverage:
    covered_files: int
    test_files: int
    orphan_keys: int

    @property
    def ratio(self) -> float:
        return self.covered_files / self.test_files if self.test_files else 1.0

    @property
    def is_healthy(self) -> bool:
        return self.ratio >= MIN_FILE_COVERAGE


def measure_durations_coverage(repo: Path) -> DurationsCoverage | None:
    """Return the coverage of *repo*'s durations file, or ``None`` if it has no test tree.

    ``None`` is "this venue cannot answer" (an installed teatree with no
    checkout), never "healthy" — the caller stays silent rather than reporting a
    verdict it did not establish.
    """
    tests_dir = repo / _TESTS_DIR
    if not tests_dir.is_dir():
        return None

    try:
        test_files = {path.relative_to(repo).as_posix() for path in tests_dir.glob("**/test_*.py")}
    except Exception:  # noqa: BLE001 — a doctor check must never crash the run
        return None
    if not test_files:
        return None

    recorded = read_durations(repo / DURATIONS_PATH)
    return DurationsCoverage(
        covered_files=len(recorded.keys() & test_files),
        test_files=len(test_files),
        orphan_keys=sum(1 for path in recorded if not (repo / path).is_file()),
    )
