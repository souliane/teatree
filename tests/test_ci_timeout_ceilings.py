"""The per-test ceiling in pyproject stays tight.

The ini value is inherited by ``dev/test-affected.sh``, ``dev/ci-shard.sh`` and every
bare ``uv run pytest``, which are exactly where a fast hang signal is worth most. A
contended lane states its own ``-o timeout=`` instead of raising the ini.
"""

import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]

# The tight local ceiling: high enough for the slowest honest test, low enough
# that a hang is a fast signal rather than a coffee break.
MAX_INI_TIMEOUT_SECONDS = 60


class TestTheIniCeilingStaysTight:
    def test_pyproject_keeps_the_fast_local_hang_signal(self) -> None:
        config = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        ini_timeout = config["tool"]["pytest"]["ini_options"]["timeout"]
        assert ini_timeout <= MAX_INI_TIMEOUT_SECONDS, (
            "The sharded CI lane's contention is paid for by its own `-o timeout=` override, not by "
            "raising the ini every local run inherits — a raised ini turns a hang into a coffee break "
            "in `dev/test-affected.sh`, `dev/ci-shard.sh` and every bare `uv run pytest`."
        )
