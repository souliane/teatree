"""`t3 teatree run lint` reads the tree. It must not be able to rewrite it.

A project may set `fix = true`, so a bare `ruff check` rewrites files, the ones the agent did
not author included. A lint run must never write.

There is a sharper edge behind it. Ruff applies `exclude`/`extend-exclude` while walking
a directory, but NOT to a path named on the command line — so a fixing run pointed at a
file rewrites one the config deliberately excludes. Scoping the fix to changed files, or
gating it on a clean tree, leaves both edges intact: the first hands ruff explicit paths
(walking straight into the second), and the second refuses exactly when linting is most
useful while still writing whenever the tree happens to be clean. Refusing to write at
all is the only shape that closes both, and it costs nothing that cannot be asked for.

So this is judged on the flag itself: the read-only switch is handed to a REAL ruff over a
`fix = true` scratch repo to prove it leaves the tree alone, and that `--fix` after it still
writes. The controls run the same probe without the flag — a probe that cannot observe a
rewrite would report both states identically.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from teatree.agent_sandbox.ruff_read_only import RUFF_READ_ONLY

#: An unused import (F401) — a violation with a fix ruff applies without being asked
#: when `fix = true`.
FIXABLE_SOURCE = "import os\nimport sys\n"

RUFF = shutil.which("ruff")

pytestmark = pytest.mark.skipif(RUFF is None, reason="needs the repo's own ruff on PATH")


def scratch_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A `fix = true` project holding a fixable file and an `extend-exclude`d one."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff]\nfix = true\nextend-exclude = ["generated.py"]\nlint.select = ["F401"]\n',
        encoding="utf-8",
    )
    walked, excluded = tmp_path / "walked.py", tmp_path / "generated.py"
    walked.write_text(FIXABLE_SOURCE, encoding="utf-8")
    excluded.write_text(FIXABLE_SOURCE, encoding="utf-8")
    return walked, excluded


def run_ruff(cwd: Path, flags: list[str]) -> int:
    assert RUFF is not None
    return subprocess.run([RUFF, "check", *flags], cwd=cwd, capture_output=True, text=True, check=False).returncode


def test_the_read_only_flag_leaves_a_fix_true_tree_untouched(tmp_path: Path) -> None:
    walked, excluded = scratch_repo(tmp_path)

    rc = run_ruff(tmp_path, [RUFF_READ_ONLY])

    assert walked.read_text(encoding="utf-8") == FIXABLE_SOURCE, "the read-only flag rewrote a walked file"
    assert excluded.read_text(encoding="utf-8") == FIXABLE_SOURCE, "the read-only flag rewrote an extend-excluded file"
    assert rc != 0, "ruff reported nothing to fix, so leaving the tree alone proves nothing"


def test_the_probe_sees_a_rewrite_when_the_flag_is_dropped(tmp_path: Path) -> None:
    # The control for the two assertions above: without `--no-fix` the very same probe
    # reports the tree rewritten, so its silence above is evidence rather than blindness.
    walked, _ = scratch_repo(tmp_path)

    run_ruff(tmp_path, [])

    assert walked.read_text(encoding="utf-8") != FIXABLE_SOURCE


def test_naming_an_excluded_path_rewrites_it_without_the_flag(tmp_path: Path) -> None:
    # The second edge, pinned as fact: `extend-exclude` does not survive a path named on
    # the command line, so scoping a fixing run to changed files would walk into it.
    _, excluded = scratch_repo(tmp_path)

    run_ruff(tmp_path, [excluded.name])

    assert excluded.read_text(encoding="utf-8") != FIXABLE_SOURCE


def test_the_operator_can_still_opt_back_in_to_writing(tmp_path: Path) -> None:
    # A `--fix` after the read-only flag lands last, and ruff takes the last of the pair.
    # Without this the read-only default is a dead end.
    walked, _ = scratch_repo(tmp_path)

    run_ruff(tmp_path, [RUFF_READ_ONLY, "--fix"])

    assert walked.read_text(encoding="utf-8") != FIXABLE_SOURCE


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
