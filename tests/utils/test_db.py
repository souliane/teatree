import ast
import os
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from teatree.utils import db
from teatree.utils import run as utils_run_mod


@pytest.fixture
def dump(tmp_path: Path) -> str:
    path = tmp_path / "dump.pgsql"
    path.write_bytes(b"PGDMP-fake-dump")
    return str(path)


def test_db_restore_uses_pg_restore_when_supported(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    commands: list[list[str]] = []
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_USER", "postgres")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret")

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        commands.append(args)
        if args[:2] == ["pg_restore", "-l"]:
            return CompletedProcess(args, 0, "toc", "")
        if args[0] == "pg_restore":
            return CompletedProcess(args, 0, "", "")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    db.db_restore("wt_123", dump)

    assert commands[0][:2] == ["pg_restore", "-l"]
    assert commands[1][:2] == ["dropdb", "-h"]
    assert commands[2][:2] == ["createdb", "-h"]
    assert commands[3][0] == "pg_restore"


def test_drop_db_forwards_host_and_env_like_db_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """``drop_db`` must accept and forward ``host``/``env`` symmetrically with ``db_exists``.

    The create/import counterpart (``db_exists``) connects with the
    worktree's resolved host and env; ``drop_db`` connected only with the
    resolved user and fell back to the bare process-env host/env. On a
    host where the worktree's postgres is not on ``localhost`` (or needs a
    distinct PGPORT/PGPASSWORD), that asymmetry makes the drop target the
    wrong server.
    """
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "default.localhost")

    commands: list[list[str]] = []
    seen_env: list[dict[str, str] | None] = []

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        commands.append(args)
        seen_env.append(env)
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    db.drop_db("wt_88", user="db_superuser", host="db.internal", env={"PGPORT": "5544"})

    assert commands[0][0] == "dropdb"
    assert commands[0][2] == "db.internal"
    assert commands[0][4] == "db_superuser"
    assert seen_env[0] == {"PGPORT": "5544"}


def test_drop_db_defaults_to_process_env_host_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no ``host``/``env`` passed, ``drop_db`` keeps the legacy default behavior."""
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.delenv("POSTGRES_PORT", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "default.localhost")
    monkeypatch.setenv("POSTGRES_USER", "postgres")

    commands: list[list[str]] = []

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        commands.append(args)
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    db.drop_db("wt_89")

    assert commands[0][2] == "default.localhost"
    assert commands[0][4] == "postgres"


def test_db_helpers_cover_env_exists_and_psql_fallback(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.delenv("POSTGRES_PORT", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_USER", "worker")

    commands: list[list[str]] = []

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        commands.append(args)
        if args[:2] == ["pg_restore", "-l"]:
            return CompletedProcess(args, 1, "", "input file appears to be a text format dump. Please use psql.")
        if args[0] == "psql" and "-lqt" in args:
            return CompletedProcess(args, 0, "wt_42 | owner\n", "")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    assert db.pg_env().get("PGPASSWORD") is None
    assert db.pg_host() == "db.internal"
    assert db.pg_user() == "worker"
    db.db_restore("wt_42", dump)
    assert db.db_exists("wt_42") is True
    assert commands[3][0] == "psql"
    assert "ON_ERROR_STOP=1" in commands[3]


def test_db_exists_raises_when_psql_cannot_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """A psql that could not connect is NOT evidence the database is absent.

    The host-side probe fails closed (missing credential, container-only
    network) and psql exits non-zero with empty stdout. The old code accepted
    any exit code and read the empty listing as "database does not exist" — a
    false negative that made ``worktree status`` claim a live DB was missing.
    The truthful contract raises so the caller surfaces the real reason.
    """

    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        if args[0] == "psql" and "-lqt" in args:
            return CompletedProcess(args, 2, "", "psql: error: connection to server failed")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(utils_run_mod.CommandFailedError):
        db.db_exists("wt_live")


def test_db_restore_raises_when_restore_commands_fail(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        if args[:2] == ["pg_restore", "-l"]:
            return CompletedProcess(args, 0, "toc", "")
        if args[0] == "pg_restore":
            return CompletedProcess(args, 1, "", "")
        if args[0] == "psql":
            return CompletedProcess(args, 1, "", "")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="pg_restore failed"):
        db.db_restore("wt_55", dump)


def test_db_restore_raises_when_psql_restore_fails(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        if args[:2] == ["pg_restore", "-l"]:
            return CompletedProcess(args, 1, "", "input file appears to be a text format dump. Please use psql.")
        if args[0] == "psql":
            return CompletedProcess(args, 1, "", "")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="psql restore failed"):
        db.db_restore("wt_56", dump)


OLDER_SERVER = (
    'pg_restore: error: could not execute query: ERROR:  unrecognized configuration parameter "transaction_timeout"\n'
    "Command was: SET transaction_timeout = 0;\n"
)
MISSING_ROLE = 'pg_restore: error: could not execute query: ERROR:  role "app" does not exist\n'


IGNORED = "pg_restore: warning: errors ignored on restore: {}\n"


@pytest.mark.parametrize(
    ("returncode", "stderr", "restored"),
    [
        (1, OLDER_SERVER * 3 + IGNORED.format(3), True),
        (1, OLDER_SERVER + MISSING_ROLE + IGNORED.format(2), False),
        (-9, OLDER_SERVER * 3 + IGNORED.format(3), False),
        (-9, OLDER_SERVER * 3, False),
        (1, OLDER_SERVER * 3, False),
        (1, OLDER_SERVER * 3 + IGNORED.format(4), False),
        (1, OLDER_SERVER * 3 + IGNORED.format(0), False),
        (1, OLDER_SERVER * 3 + IGNORED.format(3) * 2, False),
        (1, OLDER_SERVER * 6 + IGNORED.format(2), True),
    ],
    ids=[
        "only the setting an older server does not know",
        "another error beside it",
        "ended by a signal after its summary",
        "ended by a signal before its summary",
        "no summary of the errors it ignored",
        "a summary counting more errors than it named",
        "a summary counting no error",
        "two summaries",
        "four jobs as captured from 17.12 into 14.25, where the summary counts the leader's two",
    ],
)
def test_db_restore_accepts_a_newer_client_s_setting_an_older_server_refuses(
    monkeypatch: pytest.MonkeyPatch, dump: str, returncode: int, stderr: str, *, restored: bool
) -> None:
    def fake_run(args: list[str], **_kwargs: object) -> CompletedProcess[str]:
        if args[0] == "pg_restore" and "-d" in args:
            return CompletedProcess(args, returncode, "", stderr)
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    if restored:
        db.db_restore("wt_72", dump)
    else:
        with pytest.raises(RuntimeError, match="pg_restore failed"):
            db.db_restore("wt_72", dump)


def test_db_restore_detects_truncated_pg_restore(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        if args[:2] == ["pg_restore", "-l"]:
            return CompletedProcess(args, 0, "TOC", "")
        if args[0] == "pg_restore" and "-d" in args:
            return CompletedProcess(args, 0, "", "WARNING: could not read data")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Corrupt or truncated dump"):
        db.db_restore("wt_70", dump)


def test_db_restore_detects_truncated_psql(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    def fake_run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **_kwargs: object,
    ) -> CompletedProcess[str]:
        if args[:2] == ["pg_restore", "-l"]:
            return CompletedProcess(args, 1, "", "input file appears to be a text format dump. Please use psql.")
        if args[0] == "psql":
            return CompletedProcess(args, 0, "", "unexpected EOF on client connection")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Corrupt or truncated dump"):
        db.db_restore("wt_71", dump)


def test_pg_env_includes_port_but_ignores_literal_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret")
    monkeypatch.delenv("POSTGRES_PASSWORD_PASS_KEY", raising=False)
    monkeypatch.delenv("PGPASSWORD", raising=False)

    env = db.pg_env()

    assert env["PGPORT"] == "5433"
    assert "PGPASSWORD" not in env


def test_pg_env_omits_port_when_unset() -> None:
    env = db.pg_env(base={})

    assert "PGPORT" not in env


def test_pg_env_resolves_password_via_pass_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """``pg_env`` reads the password from ``pass`` when ``POSTGRES_PASSWORD_PASS_KEY`` is set.

    The literal value never appears in ``os.environ`` — the only secret
    delivery channel is the in-memory ``PGPASSWORD`` value placed on the
    returned ``env`` dict.
    """
    from unittest.mock import patch

    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.setenv("POSTGRES_PASSWORD_PASS_KEY", "teatree/wt/42/postgres")
    with patch("teatree.utils.postgres_secret.secrets.read_pass", return_value="from-pass"):
        env = db.pg_env()
    assert env["PGPASSWORD"] == "from-pass"
    # The literal value must not be planted into the original process env.
    assert os.environ.get("POSTGRES_PASSWORD", "") == ""


def test_db_restore_refuses_to_drop_when_the_dump_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Dropping first turns an absent dump into an unrecoverable loss of the database.
    commands: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> CompletedProcess[str]:
        commands.append(args)
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="missing or empty"):
        db.db_restore("wt_live", "/nonexistent/dump.pgsql")
    assert commands == []


def test_unrecognized_dump_cannot_reach_database_replacement(monkeypatch: pytest.MonkeyPatch, dump: str) -> None:
    commands = []

    def inspect(args: list[str], **_kwargs: object) -> CompletedProcess[str]:
        commands.append(args[0])
        return CompletedProcess(args, int(args[0] == "pg_restore"), "", "unrecognized archive")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", inspect)
    with pytest.raises(RuntimeError, match="unrecognized archive"):
        db.db_restore("wt_existing", dump)
    assert commands == ["pg_restore"]


def test_db_restore_refuses_to_drop_when_the_dump_is_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty = tmp_path / "truncated.pgsql"
    empty.write_bytes(b"")
    commands: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> CompletedProcess[str]:
        commands.append(args)
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(utils_run_mod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="missing or empty"):
        db.db_restore("wt_live", str(empty))
    assert commands == []


class TestPgHostResolvesTheServerVenue:
    """``localhost`` is the container's own loopback, not the host that publishes 5432."""

    def test_explicit_override_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("POSTGRES_HOST", "db.internal")
        assert db.pg_host() == "db.internal"

    def test_native_run_stays_localhost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("POSTGRES_HOST", raising=False)
        monkeypatch.setattr("teatree.utils.host_os.running_in_a_container", lambda: False)
        assert db.pg_host() == "localhost"

    def test_containerized_run_names_the_docker_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("POSTGRES_HOST", raising=False)
        monkeypatch.setattr("teatree.utils.host_os.running_in_a_container", lambda: True)
        monkeypatch.setattr("teatree.utils.ports.socket.gethostbyname", lambda _n: "192.168.65.254")
        assert db.pg_host() == "host.docker.internal"

    def test_empty_override_is_not_a_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("POSTGRES_HOST", "")
        monkeypatch.setattr("teatree.utils.host_os.running_in_a_container", lambda: False)
        assert db.pg_host() == "localhost"


def test_every_postgres_tool_call_in_the_db_helpers_is_bounded() -> None:
    tree = ast.parse(Path(db.__file__).read_text(encoding="utf-8"))
    runner_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"run_checked", "run_allowed_to_fail"}
    ]

    unbounded = [node.lineno for node in runner_calls if "timeout" not in {kw.arg for kw in node.keywords}]

    assert len(runner_calls) >= 7
    assert unbounded == []
