"""The shared database service's login as the factory reads it: the secret store's password before the env's."""

from collections.abc import Mapping

from teatree.seam_default.credentials import read_factory_secret_or_default
from teatree.utils.db import pg_host
from teatree.utils.env import environ
from teatree.utils.postgres_login import SharedLogin


def factory_superuser(env: Mapping[str, str] | None = None) -> str:
    return SharedLogin.from_env(environ() if env is None else env).user


def factory_superuser_password(env: Mapping[str, str] | None = None) -> str:
    stored = read_factory_secret_or_default("dev_db_password", "")
    return SharedLogin.from_env(environ() if env is None else env, stored_password=stored).password


def shared_db_host() -> str:
    return pg_host()


def shared_db_port(env: Mapping[str, str] | None = None) -> str:
    return str(SharedLogin.from_env(environ() if env is None else env).port)
