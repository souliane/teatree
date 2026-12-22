"""The control database's one home: where its PostgreSQL URL is read, and the ``DATABASES`` built from it.

The URL is ``FACTORY_CONTROL_DB_URL`` when set, else the secret a deployed venue mounts as ``factory-control-db-url``.
Imports nothing Django, so the cold readers and the hooks can resolve the same URL before any settings load.
No message built here carries the URL: it holds the database password.
"""

import os
from collections.abc import Mapping
from typing import cast
from urllib.parse import parse_qsl, unquote, urlsplit

from teatree.utils.libpq import LIBPQ_ENVIRONMENT
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING, mounted_payload

URL_SETTING = "FACTORY_CONTROL_DB_URL"
MOUNTED_URL_ID = "factory-control-db-url"
#: Every setting through which a process finds the control database: its URL and the directory its mounted copy sits in.
REACH_SETTINGS = (URL_SETTING, MOUNT_DIR_SETTING)
ENGINE = "teatree.db.postgres"
SCHEMES = frozenset({"postgres", "postgresql"})
LOCK_TIMEOUT = "10s"
IDLE_IN_TRANSACTION_TIMEOUT = "60s"
CONNECTION_REUSE_SECONDS = 60
IDENTITY_KEYS = ("NAME", "HOST", "PORT")


class ControlDatabaseUrlError(ValueError):
    def __init__(self, problem: str) -> None:
        super().__init__(
            f"{URL_SETTING} {problem}: it must read postgresql://<user>:<password>@<host>:<port>/<database>"
        )

    @classmethod
    def not_postgresql(cls) -> "ControlDatabaseUrlError":
        return cls("names no PostgreSQL database")

    @classmethod
    def no_database(cls) -> "ControlDatabaseUrlError":
        return cls("names no database")

    @classmethod
    def bad_port(cls) -> "ControlDatabaseUrlError":
        return cls("names a port that is not a number")


def control_db_url(env: Mapping[str, str] = os.environ) -> str:
    """The URL the environment names, else the mounted secret's; empty when neither holds one."""
    return env.get(URL_SETTING, "").strip() or (mounted_payload(MOUNTED_URL_ID, env) or "").strip()


def _port(url: str) -> str:
    try:
        port = urlsplit(url).port
    except ValueError:
        raise ControlDatabaseUrlError.bad_port() from None
    return str(port or "")


def databases(
    url: str, *, lock_timeout: str = LOCK_TIMEOUT, connect_timeout: int | None = None
) -> dict[str, dict[str, object]]:
    """Django's ``DATABASES`` for *url*; an empty *url* leaves ``NAME`` empty so the first connection refuses."""
    parts = urlsplit(url)
    name = unquote(parts.path.removeprefix("/"))
    if url and parts.scheme not in SCHEMES:
        raise ControlDatabaseUrlError.not_postgresql()
    if url and not name:
        raise ControlDatabaseUrlError.no_database()
    query = dict(parse_qsl(parts.query))
    server_options = (
        f"-c lock_timeout={lock_timeout} -c idle_in_transaction_session_timeout={IDLE_IN_TRANSACTION_TIMEOUT}"
    )
    options: dict[str, object] = {
        "options": f"{server_options} {query['options']}" if "options" in query else server_options,
        **{key: value for key, value in query.items() if key in LIBPQ_ENVIRONMENT},
    }
    if connect_timeout is not None:
        options["connect_timeout"] = connect_timeout
    return {
        "default": {
            "ENGINE": ENGINE,
            "NAME": name,
            "USER": unquote(parts.username or ""),
            "PASSWORD": unquote(parts.password or ""),
            "HOST": parts.hostname or "",
            "PORT": _port(url),
            "CONN_MAX_AGE": CONNECTION_REUSE_SECONDS,
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": options,
        },
    }


def connection_keywords(
    url: str, *, connect_timeout: int, lock_timeout: str = LOCK_TIMEOUT, session_options: str = ""
) -> dict[str, object]:
    """``psycopg2.connect`` keywords for *url*, translated as Django's are, with *session_options* appended."""
    default = databases(url, lock_timeout=lock_timeout, connect_timeout=connect_timeout)["default"]
    options = dict(cast("dict[str, object]", default["OPTIONS"]))
    options["options"] = f"{options['options']} {session_options}".strip()
    named = {"user": default["USER"], "password": default["PASSWORD"], "host": default["HOST"], "port": default["PORT"]}
    return {"dbname": default["NAME"], **{key: value for key, value in named.items() if value}, **options}


def describe_target(url: str) -> str:
    """Where *url* points as ``host:port/database``, with no credential in it."""
    if not url:
        return "(no control database configured)"
    try:
        default = databases(url)["default"]
    except ControlDatabaseUrlError:
        return "(an invalid control database URL)"
    return f"{default['HOST']}:{default['PORT']}/{default['NAME']}"


def names_database(settings_dict: Mapping[str, object], url: str) -> bool:
    """Whether the connection *settings_dict* is the database *url* names: same name, host and port."""
    if not url:
        return False
    named = databases(url)["default"]
    return all(settings_dict.get(key) == named[key] for key in IDENTITY_KEYS)
