"""The libpq connection options a control-database URL may carry, each with the environment variable libpq reads."""

from typing import Final

LIBPQ_ENVIRONMENT: Final[dict[str, str]] = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "connect_timeout": "PGCONNECT_TIMEOUT",
}
