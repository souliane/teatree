"""The database rung of the disk reclaim ladder: which of the db service's databases may go, and dropping them.

Every ticket leaves databases behind on the shared service: its app database ``wt_<n>``, its test database
``test_wt_<n>`` and the ``_gw<N>`` copies of it. A ticket's databases belong to the worktree rows that name them, so the
rung asks the ladder's own question about those rows (``reclaim_disposition``): a database goes when its ticket is
delivered, merged or closed, or, for a test database, when the ticket is idle. A database no row names (a blank or stale
``db_name``) still belongs to the ticket its name carries (``wt_<ticket pk>``): it is kept while that ticket is open and
goes once it is delivered, merged or closed; one whose name carries no existing ticket goes when it has been idle for
the same window. Under disk pressure the window is the one core's ladder uses for build products
(``effective_idle_days``): it shrinks with the free space and then stops applying, and the templates keep only the two
newest. Nothing connected is touched, nothing is forced, and anything the rung cannot read is kept.
"""

import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from teatree.core.models import Ticket, Worktree
from teatree.ticket_database.reclaim_disposition import TERMINAL_STATES, worktree_kept
from teatree.ticket_database.shared_db_login import (
    factory_superuser,
    factory_superuser_password,
    shared_db_host,
    shared_db_port,
)
from teatree.ticket_database.slot_test_db import REFERENCE_NAME, REFERENCE_PREFIX, RUN_SUFFIX
from teatree.utils import db as worktree_db
from teatree.utils.db import drop_db
from teatree.utils.env import environ
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

# The migrated templates and their builds runs made before their test databases came from a DSLR snapshot.
TEMPLATE_PREFIX = "t3tmpl_"
BUILD_PREFIX = "t3build_"
TEMPLATE_STAMP = "t3-template:"
BUILD_STAMP = "t3-building:"
DAY_SECONDS = 86400
BUILDER_GRACE_SECONDS = 6 * 3600
TEMPLATES_KEPT_UNDER_PRESSURE = 2
LIST_DATABASES = (
    "SELECT d.datname || E'\\t' || pg_database_size(d.datname) || E'\\t' || "
    "(SELECT count(*) FROM pg_stat_activity a WHERE a.datname = d.datname) || E'\\t' || "
    "coalesce(extract(epoch FROM (pg_stat_file('base/' || d.oid || '/PG_VERSION')).modification)::bigint::text, '') "
    "|| E'\\t' || coalesce(shobj_description(d.oid, 'pg_database'), '') "
    "FROM pg_database d WHERE d.datname NOT IN ('template0', 'template1') ORDER BY d.datname"
)
MANAGED = re.compile(rf"(wt_|test_|{TEMPLATE_PREFIX}|{BUILD_PREFIX}).*|{REFERENCE_NAME}")
TEST_DATABASE = re.compile(rf"test_(?P<owner>.+?)(?:{RUN_SUFFIX})?(?:_gw[0-9]+)?")
TICKET_IN_NAME = re.compile(r"wt_(?P<ticket>[0-9]+)(?:_.*)?")


@dataclass(frozen=True)
class Database:
    name: str
    size: int
    sessions: int
    created: int | None
    comment: str


@dataclass(frozen=True)
class Owner:
    terminal: bool
    kept: bool


@dataclass(frozen=True)
class Decision:
    name: str
    size: int
    drop: bool
    reason: str


@dataclass(frozen=True)
class Connection:
    host: str
    user: str
    env: Mapping[str, str]


def shared_connection() -> Connection:
    kept = {name: value for name, value in environ().items() if not name.startswith("PG")}
    env = {**kept, "PGPASSWORD": factory_superuser_password(), "PGPORT": shared_db_port(), "PGCONNECT_TIMEOUT": "10"}
    return Connection(shared_db_host(), factory_superuser(), env)


def ticket_of(name: str) -> int | None:
    """The ticket a database name carries: ``wt_<pk>``, its test database and that copy's worker clones."""
    test = TEST_DATABASE.fullmatch(name)
    match = TICKET_IN_NAME.fullmatch(test.group("owner") if test else name)
    return int(match.group("ticket")) if match else None


def list_databases(connection: Connection) -> list[Database] | None:
    """The service's databases with size, sessions and creation time; ``None`` when it cannot be read."""
    command = ["psql", "-h", connection.host, "-U", connection.user, "-d", "postgres", "-Atc", LIST_DATABASES]
    result = run_allowed_to_fail(command, env=dict(connection.env), expected_codes=None)
    if result.returncode != 0:
        return None
    databases = []
    for line in result.stdout.splitlines():
        name, size, sessions, created, comment = [*line.split("\t"), "", "", "", "", ""][:5]
        if name and size.isdigit():
            databases.append(
                Database(name, int(size), int(sessions or 0), int(created) if created.isdigit() else None, comment)
            )
    return databases


def owners_by_database(now: datetime, window: timedelta) -> dict[str, list[Owner]]:
    owners: dict[str, list[Owner]] = {}
    for worktree in Worktree.objects.exclude(db_name="").select_related("ticket"):
        owner = Owner(worktree.ticket.state in TERMINAL_STATES, worktree_kept(worktree, now, window))
        owners.setdefault(worktree.db_name, []).append(owner)
    return owners


def ticket_states() -> dict[int, bool]:
    """Every ticket by pk: whether it is delivered, merged, closed or recorded."""
    return {pk: state in TERMINAL_STATES for pk, state in Ticket.objects.values_list("pk", "state")}


def _stamped(comment: str, prefix: str) -> int | None:
    match = re.fullmatch(rf"{re.escape(prefix)}([0-9]+)", comment.strip())
    return int(match.group(1)) if match else None


def _of_owners(database: Database, owners: list[Owner], *, regenerable: bool) -> Decision:
    """The decision when the worktree rows that name the database settle it."""
    if any(owner.kept for owner in owners):
        return Decision(database.name, database.size, drop=False, reason="its ticket is active")
    if all(owner.terminal for owner in owners):
        return Decision(database.name, database.size, drop=True, reason="its ticket is delivered, merged or closed")
    if regenerable:
        return Decision(
            database.name, database.size, drop=True, reason="its ticket is idle and the copy is regenerable"
        )
    return Decision(database.name, database.size, drop=False, reason="an open ticket's app database")


def _kept_regardless(database: Database, now: float) -> str | None:
    """Why the database stays whatever its tickets say, or ``None``; a stopped template build does not stay."""
    if not MANAGED.fullmatch(database.name):
        return "not a ticket or template database"
    if database.sessions > 0:
        return "a session is connected to it"
    if database.name.startswith(TEMPLATE_PREFIX):
        return "a template, capped by the template store"
    if database.name.startswith(BUILD_PREFIX):
        started = _stamped(database.comment, BUILD_STAMP)
        return "a template is being built" if started is None or now - started < BUILDER_GRACE_SECONDS else None
    if database.name.startswith(REFERENCE_PREFIX):
        started = database.created
        return "a test reference is being built" if started is None or now - started < BUILDER_GRACE_SECONDS else None
    return None


def _unowned(database: Database, now: float, idle_days: float | None) -> Decision:
    """A database no worktree row names goes once it has sat unused for the idle window; ``None`` is no wait."""
    if idle_days is None:
        return Decision(
            database.name, database.size, drop=True, reason="no worktree row names it, and the disk is short"
        )
    if database.created is None:
        return Decision(
            database.name, database.size, drop=False, reason="no worktree row names it, but its age is unknown"
        )
    age = (now - database.created) / DAY_SECONDS
    reason = f"no worktree row names it, created {age:.1f} days ago"
    return Decision(database.name, database.size, drop=age >= idle_days, reason=reason)


def _of_named_ticket(database: Database, tickets: Mapping[int, bool]) -> Decision | None:
    """The decision from the ticket the database's name carries, when no row names it; ``None`` for no such ticket."""
    pk = ticket_of(database.name)
    terminal = tickets.get(pk) if pk is not None else None
    if terminal is None:
        return None
    if terminal:
        reason = "no worktree row names it; the ticket its name carries is delivered, merged or closed"
        return Decision(database.name, database.size, drop=True, reason=reason)
    reason = "no worktree row names it, but the ticket its name carries is open"
    return Decision(database.name, database.size, drop=False, reason=reason)


def decide(
    database: Database,
    owners: Mapping[str, list[Owner]],
    *,
    now: float,
    idle_days: float | None,
    tickets: Mapping[int, bool] | None = None,
) -> Decision:
    """Whether *database* may go. ``idle_days`` is how long an unowned database must sit unused; ``None`` is no wait.

    *tickets* (pk -> terminal) settles a database no row names by the ticket its name carries.
    """
    if reason := _kept_regardless(database, now):
        return Decision(database.name, database.size, drop=False, reason=reason)
    if database.name.startswith(REFERENCE_PREFIX) and database.name in owners:
        return Decision(database.name, database.size, drop=False, reason="a worktree names this database")
    if database.name.startswith((BUILD_PREFIX, REFERENCE_PREFIX)):
        return Decision(database.name, database.size, drop=True, reason="a build that has stopped")
    test = TEST_DATABASE.fullmatch(database.name)
    owner = test.group("owner") if test else database.name
    if rows := owners.get(owner):
        return _of_owners(database, rows, regenerable=test is not None)
    if (named := _of_named_ticket(database, tickets or {})) is not None:
        return named
    return _unowned(database, now, idle_days)


def orphan_databases(idle_days: float) -> list[str] | None:
    """The worktree server's ``wt_`` databases no row names that :func:`decide` drops; ``None`` when it is unlisted."""
    databases = list_databases(Connection(worktree_db.pg_host(), worktree_db.pg_user(), worktree_db.pg_env()))
    if databases is None:
        return None
    named = set(Worktree.objects.exclude(db_name="").values_list("db_name", flat=True))
    tickets, now = ticket_states(), time.time()
    unnamed = (database for database in databases if database.name.startswith("wt_") and database.name not in named)
    return [db.name for db in unnamed if decide(db, {}, now=now, idle_days=idle_days, tickets=tickets).drop]


def plan(
    databases: Iterable[Database],
    owners: Mapping[str, list[Owner]],
    *,
    now: float,
    idle_days: float | None,
    tickets: Mapping[int, bool] | None = None,
) -> list[Decision]:
    """One decision per database; under disk pressure the templates past the newest two go as well."""
    listed = list(databases)
    decisions = {
        database.name: decide(database, owners, now=now, idle_days=idle_days, tickets=tickets) for database in listed
    }
    if idle_days is None:
        templates = sorted(
            (database for database in listed if database.name.startswith(TEMPLATE_PREFIX) and database.sessions == 0),
            key=lambda database: _stamped(database.comment, TEMPLATE_STAMP) or 0,
            reverse=True,
        )
        for database in templates[TEMPLATES_KEPT_UNDER_PRESSURE:]:
            reason = f"a template beyond the {TEMPLATES_KEPT_UNDER_PRESSURE} newest, and the disk is short"
            decisions[database.name] = Decision(database.name, database.size, drop=True, reason=reason)
    return list(decisions.values())


def drop_all(decisions: Iterable[Decision], connection: Connection, drop: Callable[..., None] = drop_db) -> list[str]:
    """Drop what the decisions say to drop; a refusal (a session appeared) leaves the database where it is."""
    lines = []
    for decision in decisions:
        if not decision.drop:
            continue
        try:
            drop(decision.name, user=connection.user, host=connection.host, env=dict(connection.env))
        except CommandFailedError as refusal:
            lines.append(f"KEPT {decision.name}: the drop was refused ({str(refusal).splitlines()[-1][:120]})")
            continue
        lines.append(f"DROPPED {decision.name} ({decision.size // 2**20} MB): {decision.reason}")
    return lines


def report(decisions: list[Decision], *, applied: bool) -> list[str]:
    total = sum(decision.size for decision in decisions)
    drops = [decision for decision in decisions if decision.drop]
    freed = sum(decision.size for decision in drops)
    verb = "DROP" if applied else "WOULD DROP"
    lines = [
        f"{verb if decision.drop else 'KEEP'} {decision.name} ({decision.size // 2**20} MB): {decision.reason}"
        for decision in decisions
    ]
    lines.append(
        f"{len(decisions)} databases, {total // 2**20} MB; {len(drops)} to drop, {freed // 2**20} MB, "
        f"{len(decisions) - len(drops)} kept, {(total - freed) // 2**20} MB"
    )
    return lines
