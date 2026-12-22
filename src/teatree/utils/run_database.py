"""The database server a run pod's tests use: one of its own beside the run, or a shared one the pod env names.

The optional component at :data:`COMPONENT` adds a server to the run pod template and sets :data:`SETTING` to its major
version, in the run's container and in the roles' configuration alike. Each pod's server starts empty, with a password
it draws at its start, answers only inside its pod and ends with it: no run reaches another run's database. Without
the component, a deployment may instead name one server every run pod reaches (``POSTGRES_HOST``, logged in to as
:class:`~teatree.utils.postgres_login.SharedLogin` reads it): what a run creates there outlives the pod, so the run
drops it itself. Either way a project's database is built where it is used, in the pod that runs its tests, never
imported by a role.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from teatree.deploy_layout import RUN_DATABASE_COMPONENT_DIR
from teatree.deploy_roles import in_control_plane
from teatree.types import DbImportStrategy
from teatree.utils.postgres_login import POSTGRES_HOST_ENV, PostgresLoginError, SharedLogin, postgres_url

SETTING: Final = "FACTORY_RUN_DATABASE"
COMPONENT: Final = RUN_DATABASE_COMPONENT_DIR
HOST: Final = "127.0.0.1"
PORT: Final = 5432
USER: Final = "run"
#: Written by the server's container at its start, read-only in the run's container; never in a Secret or the env.
PASSWORD_FILE: Final = Path("/run/factory-run-database/password")


class RunDatabaseUnavailableError(RuntimeError):
    """The run pod cannot reach its database server: the server left no password yet, or its address is malformed."""


@dataclass(frozen=True, slots=True)
class RunDatabase:
    host: str
    port: int
    user: str
    password_file: Path | None
    given_password: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "RunDatabase | None":
        """The pod's own server where the component is deployed, else the shared one the env names, else ``None``."""
        source = os.environ if env is None else env
        major = source.get(SETTING, "").strip()
        if major.isdecimal() and int(major) > 0:
            return cls(HOST, PORT, USER, PASSWORD_FILE)
        try:
            login = SharedLogin.from_env(source)
        except PostgresLoginError as exc:
            msg = f"run pods cannot reach their shared database server: {exc}"
            raise RunDatabaseUnavailableError(msg) from exc
        return cls(login.host, login.port, login.user, None, login.password) if login.host else None

    @property
    def shared(self) -> bool:
        return self.password_file is None

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    def password(self) -> str:
        if self.password_file is None:
            return self.given_password
        try:
            password = self.password_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            msg = f"the run's database left no password at {self.password_file} ({exc.strerror})"
            raise RunDatabaseUnavailableError(msg) from exc
        if not password:
            msg = f"the run's database left an empty password at {self.password_file}"
            raise RunDatabaseUnavailableError(msg)
        return password

    def url(self, name: str) -> str:
        return postgres_url(self.user, self.password(), self.host, self.port, name)


def absent_refusal(what: str) -> str:
    return (
        f"{what} needs the project's database, and run pods here reach none: deploy the component {COMPONENT}, "
        f"which gives each run pod a PostgreSQL server of its own and sets {SETTING}, or name a server every run pod "
        f"reaches with {POSTGRES_HOST_ENV} in the run pods' and the roles' environment"
    )


def project_database_refusal(what: str, strategy: DbImportStrategy | None, env: Mapping[str, str] | None = None) -> str:
    """Why *what* of a project declaring *strategy* cannot have its database in run pods here; ``""`` when it can.

    ``""`` also when the project declares no database. The run pods reach one where the component is deployed or the
    env names a shared server.
    """
    if strategy is None:
        return ""
    try:
        reached = RunDatabase.from_env(env)
    except RunDatabaseUnavailableError as exc:
        return f"{what}: {exc}"
    return "" if reached is not None else absent_refusal(what)


def held_by_run_pods(strategy: DbImportStrategy | None, env: Mapping[str, str] | None = None) -> bool:
    """Whether the run pods, not a role, hold the declared database of a project where runs write the checkouts."""
    return strategy is not None and in_control_plane(env) and not project_database_refusal("", strategy, env)


def built_in_run_pods(what: str) -> str:
    """Where the database of a project the run pods hold lives, for a role asked to import or change it."""
    return (
        f"{what}: each run pod builds the project's database on the server its tests use ({SETTING} or "
        f"{POSTGRES_HOST_ENV}) from the checkout's dump, when it has one, and its migrations when its tests run; "
        "nothing it builds outlives the run, so no role imports it"
    )


def role_refusal(what: str, strategy: DbImportStrategy | None, env: Mapping[str, str] | None = None) -> str:
    """Why a role does not do *what* to a declared project database: where it lives, or what run pods lack for it."""
    return built_in_run_pods(what) if held_by_run_pods(strategy, env) else project_database_refusal(what, strategy, env)
