"""The PostgreSQL login a process reads from its environment, the shared test server's login, a database URL."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import quote

POSTGRES_HOST_ENV: Final = "POSTGRES_HOST"
POSTGRES_PORT_ENV: Final = "POSTGRES_PORT"
POSTGRES_USER_ENV: Final = "POSTGRES_USER"
POSTGRES_PASSWORD_ENV: Final = "POSTGRES_PASSWORD"  # noqa: S105 — env-var name, not a secret
DEFAULT_PORT: Final = 5432
MAX_PORT: Final = 65535
# The stock development login, used when neither a stored password nor the environment names one.
SHARED_SUPERUSER: Final = "postgres"
SHARED_SUPERPASSWORD: Final = "postgres"


class PostgresLoginError(RuntimeError):
    pass


def env_port(env: Mapping[str, str]) -> int:
    value = env.get(POSTGRES_PORT_ENV, "").strip()
    if not value:
        return DEFAULT_PORT
    if not value.isdecimal() or not 0 < int(value) <= MAX_PORT:
        msg = f"{POSTGRES_PORT_ENV}={value!r} is not a port number"
        raise PostgresLoginError(msg)
    return int(value)


def postgres_url(user: str, password: str, host: str, port: int, database: str) -> str:
    """The address in the form every client reads: some have dropped the short ``postgres://``."""
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{database}"


@dataclass(frozen=True, slots=True)
class SharedLogin:
    host: str
    port: int
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str], *, stored_password: str = "") -> "SharedLogin":
        """The shared server's login: a stored password, then the env's names, then the development login."""
        return cls(
            env.get(POSTGRES_HOST_ENV, "").strip(),
            env_port(env),
            env.get(POSTGRES_USER_ENV, "").strip() or SHARED_SUPERUSER,
            stored_password or env.get(POSTGRES_PASSWORD_ENV, "") or SHARED_SUPERPASSWORD,
        )
