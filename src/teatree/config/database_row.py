"""The project database one ``repos`` row entry declares: its reference, what its migrate needs and its steps."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from teatree.config.repo_entry_fields import DeclaredReposError, string_map, text, texts

_DATABASE_KEYS = frozenset({"reference", "migrate_env", "steps"})
#: The step that migrates a ticket's own database runs first and is not declared.
APP_MIGRATE_STEP = "django-migrate"
APP_MIGRATE = ("manage.py", "migrate", "--no-input")
VARIANT_PLACEHOLDER = "{variant}"
#: Read by the checkout's settings: a declared value would point the migrate away from the database it targets.
TARGET_DATABASE_SETTING = "DATABASE_URL"
STEP_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


@dataclass(frozen=True, slots=True)
class DatabaseRow:
    """A repository's project database: every ticket's copy is made from the migrated ``reference``."""

    reference: str
    migrate_env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: Named commands for the checkout's Python, run in order on a ticket's copy after its migrate.
    steps: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def per_variant(self) -> bool:
        return VARIANT_PLACEHOLDER in self.reference

    def reference_for(self, variant: str) -> str:
        return self.reference.replace(VARIANT_PLACEHOLDER, variant)

    @property
    def ticket_commands(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """What runs on a ticket's copy, in order: its migrate, then the declared steps."""
        return ((APP_MIGRATE_STEP, APP_MIGRATE), *self.steps)


def database(entry: Mapping[str, object], where: str) -> DatabaseRow | None:
    declared = entry.get("database")
    if declared is None:
        return None
    where = f"{where}, database"
    if not isinstance(declared, dict):
        msg = f"{where}: must be a table"
        raise DeclaredReposError(msg)
    if unknown := sorted(set(declared) - _DATABASE_KEYS):
        msg = f"{where}: unknown key(s) {', '.join(unknown)}"
        raise DeclaredReposError(msg)
    reference = text(declared, "reference", where)
    if "{" in reference.replace(VARIANT_PLACEHOLDER, ""):
        msg = f"{where}: reference {reference!r}: the only placeholder is {VARIANT_PLACEHOLDER}"
        raise DeclaredReposError(msg)
    migrate_env = string_map(declared, "migrate_env", where)
    if TARGET_DATABASE_SETTING in migrate_env:
        msg = f"{where}: {TARGET_DATABASE_SETTING} names the database each migrate targets, so it is never declared"
        raise DeclaredReposError(msg)
    return DatabaseRow(reference=reference, migrate_env=migrate_env, steps=_steps(declared, where))


def _steps(declared: Mapping[str, object], where: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    steps = declared.get("steps", {})
    if not isinstance(steps, dict) or not all(isinstance(argv, list) and argv for argv in steps.values()):
        msg = f"{where}: steps must be a table of command word lists"
        raise DeclaredReposError(msg)
    if APP_MIGRATE_STEP in steps:
        msg = f"{where}: {APP_MIGRATE_STEP} is the ticket migrate, which always runs first"
        raise DeclaredReposError(msg)
    if bad := next((name for name in steps if not STEP_NAME.fullmatch(name)), None):
        msg = f"{where}: step name {bad!r} must be lowercase words joined by hyphens"
        raise DeclaredReposError(msg)
    return tuple((name, texts(steps, name, f"{where}, step {name!r}")) for name in steps)
