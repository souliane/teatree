"""Stateless Postgres primitives for the import engine.

No I/O on ``stdout`` and no per-run state — pure ``psql`` / ``createdb``
plumbing the importer and the snapshot warmer both build on.
"""

from teatree.utils.env import environ
from teatree.utils.network_host import is_loopback_host
from teatree.utils.run import run_allowed_to_fail

__all__ = ["is_env_error", "is_loopback_host", "rewrite_url_host", "split_password_from_url", "url_host"]


def rewrite_url_host(url: str, host: str) -> str:
    """Return *url* with its network host replaced by *host*, preserving all else.

    User, password, port, scheme, path, query and fragment are kept verbatim —
    only the host component of the authority changes. This is the host→container
    handoff every ``dockerized_migrate`` implementer needs:
    a URL built host-side names a host that does not resolve to the intended
    database inside the container's network namespace.

    >>> rewrite_url_host("postgres://u:p%40ss@localhost:5432/db", "postgres-svc")
    'postgres://u:p%40ss@postgres-svc:5432/db'
    >>> rewrite_url_host("postgres://localhost/db", "10.0.0.5")
    'postgres://10.0.0.5/db'
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    userinfo = ""
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo += f":{parts.password}"
        userinfo += "@"
    port = f":{parts.port}" if parts.port is not None else ""
    netloc = f"{userinfo}{host}{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def url_host(url: str) -> str:
    """The host component of *url*, or ``""`` when it carries none."""
    from urllib.parse import urlsplit

    return urlsplit(url).hostname or ""


def split_password_from_url(url: str) -> tuple[str, str]:
    """Return *url* with its password removed, plus that password, decoded.

    A URL handed to ``pg_dump`` rides in an argv element every account on the
    host can read from ``ps``, so PostgreSQL's own tools get the secret in ``PGPASSWORD``.
    DSLR reads it from its URL only, which ``dslr.dslr_env`` hands over in the environment.

    >>> split_password_from_url("postgres://u:p%40ss@db.example:5432/x?sslmode=require")
    ('postgres://u@db.example:5432/x?sslmode=require', 'p@ss')
    >>> split_password_from_url("postgres://db.example/x")
    ('postgres://db.example/x', '')
    """
    from urllib.parse import unquote, urlsplit, urlunsplit

    parts = urlsplit(url)
    userinfo, at_sign, hostport = parts.netloc.rpartition("@")
    if not at_sign or ":" not in userinfo:
        return url, ""
    user, _, password = userinfo.partition(":")
    scrubbed = urlunsplit((parts.scheme, f"{user}@{hostport}", parts.path, parts.query, parts.fragment))
    return scrubbed, unquote(password)


def _pg_args() -> tuple[str, str, dict[str, str]]:
    # Deferred so importing the engine facade never eagerly pulls the psycopg-backed
    # ``teatree.utils.db`` stack — only the runner/config surface is wanted by most importers.
    from teatree.utils.db import pg_env, pg_host, pg_user

    return pg_host(), pg_user(), pg_env()


def _local_db_url(db_name: str) -> str:
    # Deferred (same reason as ``_pg_args``): the DB/secret resolvers stay off the facade import path.
    from teatree.utils.db import pg_host, pg_user
    from teatree.utils.postgres_login import env_port, postgres_url
    from teatree.utils.postgres_secret import resolve_postgres_password

    return postgres_url(pg_user(), resolve_postgres_password(), pg_host(), env_port(environ()), db_name)


def _ensure_ref_db(ref_db: str, pg_host: str, pg_user: str, pg_env: dict[str, str]) -> None:
    run_allowed_to_fail(
        ["createdb", "-h", pg_host, "-U", pg_user, ref_db],
        env=pg_env,
        expected_codes=None,
    )


def _terminate_connections(db_name: str, pg_host: str, pg_user: str, pg_env: dict[str, str]) -> None:
    run_allowed_to_fail(
        [
            "psql",
            "-h",
            pg_host,
            "-U",
            pg_user,
            "-d",
            "postgres",
            "-v",
            f"dbname={db_name}",
            "-c",
            (
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :'dbname' AND pid <> pg_backend_pid()"
            ),
        ],
        env=pg_env,
        expected_codes=None,
    )


def is_env_error(stderr: str) -> bool:
    """Return True if the error is environmental (connection, auth), not data corruption."""
    env_patterns = [
        "connection refused",
        "could not connect",
        "password authentication failed",
        "ssl",
        "no pg_hba.conf entry",
        "timeout expired",
        "permission denied",
        "no space left",
        "too many clients",
        "being accessed by other users",
        "server closed the connection",
    ]
    lower = stderr.lower()
    return any(p.lower() in lower for p in env_patterns)
