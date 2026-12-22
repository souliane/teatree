import os
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.core.cleanup.cleanup import cleanup_worktree
from teatree.core.worktree.worktree_done import reap_done_worktree

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
PROOF_NOTE = "before anything is removed"


def test_the_patched_functions_promise_the_proof_once_the_whole_group_applies() -> None:
    assert PROOF_NOTE in (cleanup_worktree.__doc__ or "")
    assert PROOF_NOTE in (reap_done_worktree.__doc__ or "")


@pytest.mark.parametrize("command", ["worktree", "workspace"])
def test_the_force_help_of_the_teardown_commands_says_the_proof_still_runs(command: str) -> None:
    result = subprocess.run(
        [sys.executable, "manage.py", command, "teardown", "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env={**os.environ, "COLUMNS": "400"},
    )

    assert result.returncode == 0, result.stderr[-2000:]
    help_text = " ".join(result.stdout.split())
    assert "bypasses the vendored liveness, dirty-worktree, and commit guards" in help_text
    assert "index or working-file content" in help_text
    assert "checkout-removal proof" in help_text


_REMOVAL_ENTRY_POINTS = (
    "teatree.core.cleanup.cleanup.cleanup_worktree",
    "teatree.core.worktree.worktree_done.reap_done_worktree",
    "teatree.core.management.commands._workspace.cleanup._prune_squash_merged",
    "teatree.core.management.commands._workspace.cleanup._prune_gone_worktree",
    "teatree.core.cleanup.orphan_worktrees._keep_reason",
    "teatree.core.runners.provision._reconcile_leftover_worktree",
    "teatree.core.worktree.ticket_workspace_repair._move_one",
)
