import os
import re
import stat
from pathlib import Path

from teatree.utils.env import environ, getenv
from teatree.utils.ports import host_published_port_host
from teatree.utils.postgres_login import POSTGRES_HOST_ENV, POSTGRES_PORT_ENV, POSTGRES_USER_ENV
from teatree.utils.postgres_secret import resolve_postgres_password
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_checked

PG_COMMAND_TIMEOUT_SECONDS = 300.0
PG_RESTORE_TIMEOUT_SECONDS = 3600.0


def pg_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base) if base is not None else dict(environ())
    if password := resolve_postgres_password(env):
        env["PGPASSWORD"] = password
    if port := env.get(POSTGRES_PORT_ENV, ""):
        env["PGPORT"] = port
    return env


def pg_host() -> str:
    """The host this process reaches the Postgres server on.

    Not a bare ``localhost``: inside the containerized CLI that name is the
    container's own loopback, so every ``psql``/``createdb``/``pg_isready`` aimed
    at a server demonstrably published on the Docker host got ECONNREFUSED.
    """
    return getenv(POSTGRES_HOST_ENV) or host_published_port_host()


def pg_user() -> str:
    return getenv(POSTGRES_USER_ENV, "postgres")


_RESTORE_ERROR = "pg_restore: error:"
# pg_restore 17 zeroes this timeout on each connection it opens; a server older than the setting only reports it.
_UNKNOWN_CLIENT_SETTING = 'unrecognized configuration parameter "transaction_timeout"'
_ERRORS_IGNORED = re.compile(r"^pg_restore: warning: errors ignored on restore: (\d+)$", re.MULTILINE)
_TRUNCATION_PATTERNS = ("could not read", "unexpected EOF", "invalid page", "WARNING:  errors ignored")


def _only_settings_the_server_predates(failure: CommandFailedError) -> bool:
    """Whether ``pg_restore`` ran to its end and every error it printed is a setting an older server does not know."""
    errors = [line for line in failure.stderr.splitlines() if _RESTORE_ERROR in line]
    counted = _ERRORS_IGNORED.findall(failure.stderr)
    # The summary is printed once, at the end, and counts the leader's errors only; each job prints its own beside it.
    return (
        failure.returncode == 1
        and all(_UNKNOWN_CLIENT_SETTING in line for line in errors)
        and len(counted) == 1
        and 1 <= int(counted[0]) <= len(errors)
    )


def _check_truncation(stderr: str, db_name: str, dump_path: str) -> None:
    """Raise if stderr contains signs of a truncated or corrupt dump file."""
    lower = stderr.lower()
    for pattern in _TRUNCATION_PATTERNS:
        if pattern.lower() in lower:
            msg = f"Corrupt or truncated dump detected for {db_name} from {dump_path}: {pattern!r}"
            raise RuntimeError(msg)


def drop_db(db_name: str, *, user: str = "", host: str = "", env: dict[str, str] | None = None) -> None:
    run_checked(
        ["dropdb", "-h", host or pg_host(), "-U", user or pg_user(), "--if-exists", db_name],
        env=env if env is not None else pg_env(),
        timeout=PG_COMMAND_TIMEOUT_SECONDS,
    )


class InvalidDumpError(RuntimeError):
    """The candidate is unavailable or PostgreSQL cannot identify its dump format."""


def is_archive_dump(dump_path: str) -> bool:
    """Return true for a PostgreSQL archive, false for a recognized plain SQL dump, or raise before replacement."""
    try:
        info = Path(dump_path).stat()
    except OSError as exc:
        msg = f"Dump {dump_path} is missing or empty, or cannot be read: {exc.strerror}"
        raise InvalidDumpError(msg) from exc
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        msg = f"Dump {dump_path} is missing or empty (0-byte), or is not a regular file"
        raise InvalidDumpError(msg)
    inspection = run_allowed_to_fail(
        ["pg_restore", "-l", dump_path],
        expected_codes=None,
        timeout=PG_COMMAND_TIMEOUT_SECONDS,
        env={**environ(), "LC_ALL": "C"},
    )
    if inspection.returncode == 0:
        return True
    if "input file appears to be a text format dump" in inspection.stderr:
        return False
    msg = f"Cannot inspect {dump_path}: {inspection.stderr.strip() or f'pg_restore exited {inspection.returncode}'}"
    raise InvalidDumpError(msg)


def db_restore(db_name: str, dump_path: str, *, into_empty: bool = False) -> None:
    archive = is_archive_dump(dump_path)
    env = pg_env()
    host = pg_host()
    user = pg_user()
    if not into_empty:
        run_checked(
            ["dropdb", "-h", host, "-U", user, "--if-exists", db_name], env=env, timeout=PG_COMMAND_TIMEOUT_SECONDS
        )
        run_checked(["createdb", "-h", host, "-U", user, db_name], env=env, timeout=PG_COMMAND_TIMEOUT_SECONDS)

    if archive:
        jobs = min(os.cpu_count() or 2, 4)
        cmd = [
            "pg_restore",
            "-h",
            host,
            "-U",
            user,
            "-d",
            db_name,
            "--no-owner",
            "--no-acl",
            f"--jobs={jobs}",
            dump_path,
        ]
        try:
            restore = run_checked(cmd, env=env, timeout=PG_RESTORE_TIMEOUT_SECONDS)
        except CommandFailedError as exc:
            if not _only_settings_the_server_predates(exc):
                msg = f"pg_restore failed for {db_name} from {dump_path}"
                raise RuntimeError(msg) from exc
            _check_truncation(exc.stderr, db_name, dump_path)
            return
        _check_truncation(restore.stderr, db_name, dump_path)
        return

    try:
        restore = run_checked(
            ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-h", host, "-U", user, "-d", db_name, "-f", dump_path],
            env=env,
            timeout=PG_RESTORE_TIMEOUT_SECONDS,
        )
    except CommandFailedError as exc:
        msg = f"psql restore failed for {db_name} from {dump_path}"
        raise RuntimeError(msg) from exc
    _check_truncation(restore.stderr, db_name, dump_path)


def db_exists(db_name: str, *, user: str = "", host: str = "", env: dict[str, str] | None = None) -> bool:
    """Return whether *db_name* is present, having actually reached the server.

    A psql that could not connect (fail-closed credential, container-only
    network) is not evidence the database is absent — ``expected_codes=(0,)``
    makes ``run_allowed_to_fail`` raise ``CommandFailedError`` on any non-zero
    exit, so a caller surfaces the real reason instead of a false "does not
    exist". Only a clean listing yields a bool.
    """
    result = run_allowed_to_fail(
        ["psql", "-h", host or pg_host(), "-U", user or pg_user(), "-lqt"],
        env=env if env is not None else pg_env(),
        expected_codes=(0,),
        timeout=PG_COMMAND_TIMEOUT_SECONDS,
    )
    return any(line.split("|")[0].strip() == db_name for line in result.stdout.splitlines() if line)
