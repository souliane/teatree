# test-path: cross-cutting — drives the db command through the deployment role and the run database.
"""Where runs write the checkouts, `t3 db` refuses a checkout's database work and says where that database lives."""

from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.types import DbImportStrategy
from teatree.utils import run_database
from tests._control_plane import enter_control_plane

_DB = "teatree.core.management.commands.db"
WORKTREE = SimpleNamespace(worktree_path="/work/example-backend", db_name="wt42")


@pytest.mark.parametrize("verb", ["refresh", "restore-ci", "migrate-app", "reset-passwords"])
@pytest.mark.parametrize(
    ("run_pods_hold", "database", "said"),
    [
        pytest.param("17", {"kind": "dump"}, "each run pod builds the project's database", id="held-by-run-pods"),
        pytest.param("", {"kind": "dump"}, run_database.COMPONENT, id="no-run-database"),
        pytest.param("17", None, "runs what the checkout names", id="no-database-declared"),
    ],
)
def test_a_role_refuses_the_database_work_and_says_where_it_lives_or_what_is_missing(
    monkeypatch: pytest.MonkeyPatch, verb: str, run_pods_hold: str, database: DbImportStrategy | None, said: str
) -> None:
    enter_control_plane(monkeypatch)
    monkeypatch.setenv(run_database.SETTING, run_pods_hold)
    overlay = SimpleNamespace(db_import_strategy=lambda _worktree: database)
    stderr = StringIO()

    with (
        patch(f"{_DB}.resolve_worktree", return_value=WORKTREE),
        patch(f"{_DB}.get_overlay", return_value=overlay),
        pytest.raises(SystemExit, match="1"),
    ):
        call_command("db", verb, stderr=stderr)

    assert stderr.getvalue().startswith(f"the database work of {WORKTREE.worktree_path}")
    assert said in stderr.getvalue()
