import time
from pathlib import Path

import pytest

from teatree.core.cleanup import cleanup
from teatree.core.models import Worktree
from teatree.utils import db

HANG_SECONDS = 5
BOUND_SECONDS = 0.5


@pytest.fixture
def dropdb_that_hangs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "dropdb"
    script.write_text(f"#!/bin/sh\nsleep {HANG_SECONDS}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv("POSTGRES_HOST", "db")
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    monkeypatch.setattr(cleanup, "drop_db", db.drop_db)
    monkeypatch.setattr(db, "PG_COMMAND_TIMEOUT_SECONDS", BOUND_SECONDS)


@pytest.mark.usefixtures("dropdb_that_hangs")
def test_a_hung_dropdb_ends_at_its_timeout_as_a_teardown_step_error() -> None:
    step_errors: list[str] = []
    started = time.monotonic()

    cleanup._drop_worktree_db(None, Worktree(db_name="wt_7", repo_path="example-product"), step_errors)

    assert time.monotonic() - started < HANG_SECONDS - 2
    [error] = step_errors
    assert error.startswith("dropdb failed for wt_7")
    assert "timed out" in error
