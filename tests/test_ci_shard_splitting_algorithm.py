"""The local shard twin assigns test files like the CI shard lane and blocks tach's impact plugin.

``dev/ci-shard.sh`` reproduces one CI shard locally: it runs the files ``scripts/ci/assign_shards.py``
gives its group instead of letting pytest-split re-split them, and it blocks tach's pytest plugin.
"""

from importlib.metadata import entry_points
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LOCAL_TWIN = _REPO_ROOT / "dev" / "ci-shard.sh"


class TestTheShardTwinBlocksTheImpactPlugin:
    """tach's pytest plugin analyses every collected item once `main` resolves, and discards it without `--tach`."""

    def test_the_local_twin_blocks_it(self) -> None:
        twin = _LOCAL_TWIN.read_text(encoding="utf-8")
        assert "-p no:tach" in twin[twin.index("exec uv run") :], (
            "dev/ci-shard.sh reproduces the CI shard's flags; a local checkout always has `main`."
        )

    def test_the_blocked_name_is_the_name_tach_registers(self) -> None:
        registered = {ep.name for ep in entry_points(group="pytest11") if ep.value == "tach.pytest_plugin"}
        assert registered == {"tach"}, (
            "pytest ignores `-p no:<name>` for a name nothing registers, so a renamed entry point "
            "would bring the plugin back with every assertion above still green."
        )


class TestTheLocalTwinAssignsLikeCi:
    def test_it_runs_the_files_the_assignment_gives_the_group(self) -> None:
        twin = _LOCAL_TWIN.read_text(encoding="utf-8")
        launch = twin[twin.index("exec uv run") :]
        assert "assign_shards.py" in twin
        assert "--splits" not in launch.replace("--splits-file", "")
        assert "--splitting-algorithm" not in launch
