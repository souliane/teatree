"""`t3 <overlay> run tests` in an agent slot: pytest from the run's checkout, against the server its run pod reaches.

In an Nx checkout `run tests` and `run lint` are the checkout's own `nx test` and `nx lint`.
"""

import fcntl
import hashlib
import json
import os
import subprocess  # noqa: S404 — runs uv from the slot's own PATH, never through a shell
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from os.path import commonpath
from pathlib import Path
from typing import TextIO

from teatree.agent_sandbox import bridge_client
from teatree.agent_sandbox.env_scope import RUN_CONTEXT_SETTING
from teatree.agent_sandbox.t3_routes import without_overlay
from teatree.quality.full_suite_invocation import positional_args, short_option, worker_count
from teatree.ticket_database.checkout_pytest import (
    CREATE_DB,
    PYTEST_ADDOPTS,
    REUSE_DB,
    VENV,
    has_django_database_options,
    pytest_config,
    uv_run,
    worker_restart_args,
)
from teatree.ticket_database.slot_test_db import (
    DUMP_GLOB_KEY,
    DamagedReferenceError,
    MigrationInputs,
    SlotTestDb,
    TestDatabaseUnavailableError,
)
from teatree.ticket_database.suite_server import TEST_DATABASE_ENV_KEY
from teatree.utils.env import own_settings_environment, scoped_environ
from teatree.utils.git_containment.keying import checkouts_root
from teatree.utils.postgres_login import POSTGRES_HOST_ENV, POSTGRES_PASSWORD_ENV, POSTGRES_PORT_ENV, POSTGRES_USER_ENV
from teatree.utils.run import TextPipe
from teatree.utils.run_database import COMPONENT as RUN_DATABASE_COMPONENT
from teatree.utils.run_database import RunDatabase, RunDatabaseUnavailableError, absent_refusal

DEFAULT_REDIS_URL = "redis://redis:6379/0"
TEST_TENANT = "test"
# The pod's own server login; the tests get one URL.
POD_LOGIN = frozenset({POSTGRES_HOST_ENV, POSTGRES_PORT_ENV, POSTGRES_USER_ENV, POSTGRES_PASSWORD_ENV})
LIBPQ_PREFIX = "PG"
LOCK_DIRECTORY = Path(tempfile.gettempdir())
#: What a person sets for a run by hand; pytest-django also reads tox's name as a suffix before the worker id.
_RUN_BY_HAND_ONLY = (PYTEST_ADDOPTS, "UV_NO_SYNC", "TOX_PARALLEL_ENV")
MIGRATE = ("python", "manage.py", "migrate", "--noinput")
DJANGO_KEY_SETTING = "DJANGO_SECRET_KEY"
# A checkout's settings may refuse to load without a key, migrate included; migrations never use its value.
TEMPLATE_BUILD_DJANGO_KEY = "placeholder-for-the-reference-build-migrate-only"
HELP_FLAGS = frozenset({"-h", "--help"})
USAGE = (
    "usage: t3 run tests [--] <test files, directories or node ids> [pytest options]\n"
    "Runs the named tests from this checkout against the run pod's database server; the whole suite is CI's job.\n"
    "For pytest-django the runner first restores the ticket's test databases from the migrated reference.\n"
)
# The dslr installed with teatree's own dependencies, beside the interpreter running this slot's t3.
INSTALLED_DSLR = Path(sys.executable).with_name("dslr")
NO_TESTS_NAMED = "name the tests to run; the whole suite is CI's job"
UNCOUNTED_WORKERS = "give -n a number of workers (-n 2): each worker's database is restored before pytest starts"
NX_WORKSPACE_MARKER = "nx.json"
NX_TARGETS = {"tests": "test", "lint": "lint"}
# Kept off the Nx cloud; no daemon outlives the run.
NX_ENVIRONMENT = {"NX_CLOUD_ACCESS_TOKEN": "", "NX_NO_CLOUD": "true", "NX_DAEMON": "false"}
NPX_NX = ("npx", "--no-install", "nx")


class NoRunCheckoutError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Checkout:
    path: Path
    db_name: str
    dump_glob: str = ""
    server_variable: str = ""

    def run_with_its_own_databases(self, slot: Mapping[str, str], pytest_args: Sequence[str]) -> int:
        if not slot.get(self.server_variable):
            sys.stderr.write(
                f"t3 run tests: {self.path} makes its own test databases on the server {self.server_variable} names, "
                f"and this run pod has none: deploy the component {RUN_DATABASE_COMPONENT}\n"
            )
            return bridge_client.EX_UNAVAILABLE
        environment = {**slot, "UV_PROJECT_ENVIRONMENT": str(self.path / VENV)}
        for name in _RUN_BY_HAND_ONLY:
            environment.pop(name, None)
        return _run_command([*uv_run(self.path), "pytest", *pytest_args], self.path, environment, ()).returncode


def pytest_arguments(args: Sequence[str]) -> list[str] | None:
    words = without_overlay(args)
    if words[:2] != ["run", "tests"]:
        return None
    rest = words[2:]
    return rest[1:] if rest[:1] == ["--"] else rest


def nx_task(args: Sequence[str]) -> tuple[str, list[str]] | None:
    match without_overlay(args):
        case ["run", verb, "--", *rest] if verb in NX_TARGETS:
            return NX_TARGETS[verb], rest
        case ["run", verb, *rest] if verb in NX_TARGETS:
            return NX_TARGETS[verb], rest
    return None


def nx_workspace(cwd: Path) -> Path | None:
    return next((folder for folder in (cwd, *cwd.parents) if (folder / NX_WORKSPACE_MARKER).is_file()), None)


def run_nx(
    target: str, nx_args: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> int | None:
    """Run `nx <target>` from the Nx checkout around *cwd*; ``None`` when *cwd* is in no Nx checkout."""
    root = nx_workspace((cwd or Path.cwd()).resolve())
    if root is None:
        return None
    if not (root / "node_modules" / ".bin" / "nx").exists():
        sys.stderr.write(
            f"t3 run {target}: {root} has no installed node_modules; run `npm ci` there, then run it again\n"
        )
        return bridge_client.EX_UNAVAILABLE
    slot = checkout_environment(os.environ if env is None else env)
    environment = {**slot, **NX_ENVIRONMENT}
    return subprocess.run(  # noqa: S603 — no shell; npx from the slot's PATH runs the checkout's own nx
        [*NPX_NX, target, *nx_args], cwd=root, env=environment, check=False
    ).returncode


def checkout_here(env: Mapping[str, str], cwd: Path) -> Checkout:
    snapshot = env.get(RUN_CONTEXT_SETTING)
    if not snapshot:
        msg = f"{cwd} is not inside a factory run, so no run record names its checkout; start a new run on the ticket"
        raise NoRunCheckoutError(msg)
    try:
        rows = [
            entry["fields"]
            for entry in json.loads(Path(snapshot).read_text(encoding="utf-8"))
            if entry["model"].endswith(".worktree")
        ]
        checkouts = [
            Checkout(
                Path(row["extra"]["worktree_path"]).resolve(),
                row["db_name"],
                row["extra"].get(DUMP_GLOB_KEY, ""),
                row["extra"].get(TEST_DATABASE_ENV_KEY, ""),
            )
            for row in rows
            if row["extra"].get("worktree_path")
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        msg = f"this run's record cannot be read from {cwd} ({exc}); start a new run on the ticket"
        raise NoRunCheckoutError(msg) from exc
    inside = [checkout for checkout in checkouts if cwd.is_relative_to(checkout.path)]
    if not inside:
        known = ", ".join(str(checkout.path) for checkout in checkouts) or "none recorded"
        msg = f"{cwd} is outside the run's checkouts ({known}); change into one of them and run the tests again"
        raise NoRunCheckoutError(msg)
    deepest = max(inside, key=lambda checkout: len(checkout.path.parts))
    if not deepest.db_name:
        msg = f"this run's record names no database for {deepest.path}; start a new run on the ticket so it records one"
        raise NoRunCheckoutError(msg)
    return deepest


@contextmanager
def _file_lock(path: Path, where: str) -> Iterator[TextIO]:
    with path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.stderr.write(f"t3 run tests: waiting for the run on {where} to finish\n")
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def checkout_environment(source: Mapping[str, str]) -> dict[str, str]:
    """What every child of a checkout's test run starts from: the slot's environment without the pod's own settings."""
    return {
        name: value
        for name, value in own_settings_environment(source).items()
        if name not in POD_LOGIN and not name.startswith(LIBPQ_PREFIX)
    }


def _reached_server(
    source: Mapping[str, str], slot: Mapping[str, str], checkout: Checkout
) -> tuple[RunDatabase, SlotTestDb]:
    """The server the run pod's tests use and the psql environment that logs in to it, or why there is none to use."""
    if (server := RunDatabase.from_env(source)) is None:
        raise RunDatabaseUnavailableError(absent_refusal(f"the tests of {checkout.path}"))
    login = {**slot, "PGPASSWORD": server.password(), "PGCONNECT_TIMEOUT": "10"}
    database = SlotTestDb(server, name=checkout.db_name, env=login)
    if database.login_refused():
        msg = (
            f"the database server {server.address} did not accept the run pod's login, "
            "so report this to the factory instead of changing the database role or running pytest by hand"
        )
        raise RunDatabaseUnavailableError(msg)
    return server, database


def _run_command(
    command: Sequence[str], cwd: Path, env: Mapping[str, str], locks: tuple[int, ...], *, capture: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — no shell; uv and the dump restore with fixed arguments
        command,
        cwd=cwd,
        env=env,
        pass_fds=locks,
        capture_output=capture,
        text=True,
        errors="replace",
        check=False,
    )


def _say_on_stderr(message: str) -> None:
    sys.stderr.write(f"{message}\n")


def _drop_the_run_s_test_databases(database: SlotTestDb, holder: TextPipe) -> None:
    if left := database.drop_test_databases(holder):
        _say_on_stderr(
            f"t3 run tests: {', '.join(left)} stays on the shared server (still in use, or the server did not answer); "
            "database reclaim can drop it once idle"
        )


def _collection_targets(pytest_args: Sequence[str], checkout: Path, *, defaults: bool = False) -> list[str]:
    possible: list[str] = []
    targets = positional_args(pytest_args, on_ambiguous=possible.append)
    # A plugin value cannot establish a named run. If it is a path, validate it alongside the definite targets.
    if defaults or targets:
        targets.extend(arg for arg in possible if (checkout / arg.partition("::")[0]).exists())
    return targets


def _test_directory(pytest_args: Sequence[str], checkout: Path) -> Path:
    directories = []
    for word in _collection_targets(pytest_args, checkout):
        name = word.partition("::")[0]
        path = (checkout / name).resolve()
        if path == checkout or not path.is_relative_to(checkout) or not path.exists():
            raise ValueError(NO_TESTS_NAMED)
        directories.append(path if path.is_dir() else path.parent)
    if not directories:
        raise ValueError(NO_TESTS_NAMED)
    return Path(commonpath(directories))


def _before_separator(argv: Sequence[str]) -> Sequence[str]:
    return argv[: argv.index("--")] if "--" in argv else argv


def _requested_workers(options: Sequence[str]) -> int:
    if any(short_option(arg).startswith(("-c", "--config-file", "@")) or "addopts=" in arg for arg in options):
        msg = "use the checkout's pytest configuration and pass the test options directly"
        raise ValueError(msg)
    if any(arg.partition("=")[0] in {"--tx", "--px"} or short_option(arg).startswith("-d") for arg in options):
        raise ValueError(UNCOUNTED_WORKERS)
    if CREATE_DB in options:
        msg = f"remove {CREATE_DB} so pytest reuses the restored databases"
        raise ValueError(msg)
    if (workers := worker_count(options)) is None:
        raise ValueError(UNCOUNTED_WORKERS)
    return workers


def _pytest_options(checkout: Path, source: Mapping[str, str], pytest_args: Sequence[str]) -> tuple[list[str], int]:
    directory = _test_directory(pytest_args, checkout)
    flags, defaults = pytest_config(checkout, directory, source)
    if "--" in defaults or _collection_targets(defaults, checkout, defaults=True):
        msg = "name tests on the command line and remove collection paths from pytest defaults"
        raise ValueError(msg)
    options = [*defaults, *_before_separator(pytest_args)]
    workers = _requested_workers(options)
    flags.extend(worker_restart_args(workers, options))
    return [*defaults, *flags], workers


def run(pytest_args: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None) -> int:
    if HELP_FLAGS.intersection(_before_separator(pytest_args)):
        sys.stdout.write(USAGE)
        return 0
    source = os.environ if env is None else env
    try:
        checkout = checkout_here(source, (cwd or Path.cwd()).resolve())
        flags, workers = _pytest_options(checkout.path, source, pytest_args)
    except (NoRunCheckoutError, ValueError) as exc:
        sys.stderr.write(f"t3 run tests: {exc}\n")
        return bridge_client.EX_USAGE
    return _run_checkout(checkout, source, [*flags, *pytest_args], workers)


@dataclass(frozen=True, slots=True)
class _CheckoutRun:
    checkout: Path
    server: RunDatabase
    database: SlotTestDb
    environment: dict[str, str]
    locks: tuple[int, ...]
    workers: int
    dump_glob: str = ""

    def command(
        self, argv: Sequence[str], env: Mapping[str, str] | None = None, *, capture: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return _run_command(argv, self.checkout, self.environment if env is None else env, self.locks, capture=capture)

    def build_reference(self, reference: str, *, expected: MigrationInputs) -> str:
        """Fill *reference*: the committed test dump restored, then the newer migrations; ``""``, or why not."""
        try:
            workspace = checkouts_root(self.environment)
            if self.server.shared or not self.checkout.is_relative_to(workspace):
                return self._migrate(reference, expected)
            archive = workspace / ".teatree" / "test-references" / f"{expected.fingerprint}.dump"
            archive.parent.mkdir(parents=True, exist_ok=True)
            with _file_lock(archive.with_suffix(".lock"), reference):
                if archive.is_file():
                    self._restore_archive(reference, archive)
                    return ""
                if cause := self._migrate(reference, expected):
                    return cause
                self._publish(reference, archive)
        except DamagedReferenceError:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return str(exc)
        return ""

    def _restore_archive(self, reference: str, archive: Path) -> None:
        from teatree.utils.django_db import helpers

        try:
            self._restore(reference, archive)
        except RuntimeError as exc:
            if helpers.is_env_error(str(exc.__cause__ or exc)):
                raise
            archive.unlink(missing_ok=True)
            msg = f"could not read the cached reference {archive.name}"
            raise DamagedReferenceError(msg) from exc

    def _publish(self, reference: str, archive: Path) -> None:
        from teatree.utils.django_db.backup import PostgresTarget, publish_checked_dump

        target = PostgresTarget(
            reference, self.server.host, str(self.server.port), self.server.user, self.server.password()
        )
        publish_checked_dump(target, archive)

    def _restore(self, reference: str, dump: Path) -> None:
        from teatree.utils.db import db_restore

        login = {
            **self.database.env,
            POSTGRES_HOST_ENV: self.server.host,
            POSTGRES_PORT_ENV: str(self.server.port),
            POSTGRES_USER_ENV: self.server.user,
        }
        with scoped_environ(base=login):
            db_restore(reference, str(dump), into_empty=True)

    def _migrate(self, reference: str, expected: MigrationInputs) -> str:
        if expected.dump:
            self._restore(reference, expected.dump)
        target = self.server.url(reference)
        migrate = {**self.environment, "DATABASE_URL": target, DJANGO_KEY_SETTING: TEMPLATE_BUILD_DJANGO_KEY}
        migrated = self.command([*uv_run(self.checkout), *MIGRATE], migrate).returncode
        if migrated:
            return f"its migrate exited {migrated}"
        expected.verify(self.checkout, self.dump_glob)
        return ""

    def pytest_on_restored_databases(self, pytest: Sequence[str], pytest_args: Sequence[str]) -> int:
        from teatree.utils.django_db.dslr import DSLR_COMMAND_SETTING

        dslr = {DSLR_COMMAND_SETTING: self.environment.get(DSLR_COMMAND_SETTING) or str(INSTALLED_DSLR)}
        try:
            with scoped_environ(dslr, base=self.environment, directory=INSTALLED_DSLR.parent):
                inputs = MigrationInputs.read(self.checkout, self.dump_glob)
                build = partial(self.build_reference, expected=inputs)
                self.database.restore(inputs.fingerprint, self.workers, build, _say_on_stderr)
                inputs.verify(self.checkout, self.dump_glob)
        except TestDatabaseUnavailableError as exc:
            sys.stderr.write(f"t3 run tests: {exc}; nothing ran\n")
            return bridge_client.EX_UNAVAILABLE
        return self.command([*pytest, REUSE_DB, *pytest_args]).returncode


def _on_the_shared_server(run: _CheckoutRun, pytest: Sequence[str], pytest_args: Sequence[str]) -> int:
    with run.database.exclusive(_say_on_stderr) as server_lock:
        if server_lock is None:
            sys.stderr.write(
                f"t3 run tests: the database server {run.server.address} did not grant this run its lock on the "
                "ticket's test databases, so nothing ran; run the tests again\n"
            )
            return bridge_client.EX_UNAVAILABLE
        isolated = run.database.for_run()
        locked = replace(
            run,
            database=isolated,
            environment={**run.environment, "DATABASE_URL": run.server.url(isolated.name)},
            locks=(*run.locks, server_lock.stdin.fileno()),
        )
        try:
            try:
                return locked.pytest_on_restored_databases(pytest, pytest_args)
            finally:
                _drop_the_run_s_test_databases(isolated, server_lock)
        except TestDatabaseUnavailableError as exc:
            sys.stderr.write(f"t3 run tests: {exc}; run the tests again\n")
            return bridge_client.EX_UNAVAILABLE


def _run_checkout(checkout: Checkout, source: Mapping[str, str], pytest_args: Sequence[str], workers: int) -> int:
    slot = checkout_environment(source)
    if checkout.server_variable:
        return checkout.run_with_its_own_databases(slot, pytest_args)
    try:
        server, database = _reached_server(source, slot, checkout)
    except RunDatabaseUnavailableError as exc:
        sys.stderr.write(f"t3 run tests: {exc}\n")
        return bridge_client.EX_UNAVAILABLE
    # What else the checkout's settings read, the instance declares in FACTORY_AGENT_TASK_ENV.
    environment = {
        "REDIS_URL": DEFAULT_REDIS_URL,
        **slot,
        "UV_PROJECT_ENVIRONMENT": str(checkout.path / VENV),
        "DATABASE_URL": server.url(checkout.db_name),
        "WT_VARIANT": TEST_TENANT,
    }
    # Defaults were expanded once before provisioning, even if the config changes while migrating.
    for name in _RUN_BY_HAND_ONLY:
        environment.pop(name, None)
    # pytest inherits the lock, so a killed launcher leaves it held
    where = f"{server.address}/{checkout.db_name}"
    digest = hashlib.sha256(where.encode()).hexdigest()[:16]
    with _file_lock(LOCK_DIRECTORY / f"t3-run-tests-{digest}.lock", where) as lock:
        run = _CheckoutRun(checkout.path, server, database, environment, (lock.fileno(),), workers, checkout.dump_glob)
        pytest = [*uv_run(checkout.path), "pytest"]
        help_result = run.command([*pytest, "--help", *pytest_args], capture=True)
        if help_result.returncode:
            sys.stderr.write(help_result.stderr or help_result.stdout)
            return help_result.returncode
        if not has_django_database_options(help_result.stdout):
            return run.command([*pytest, *pytest_args]).returncode
        if server.shared:
            return _on_the_shared_server(run, pytest, pytest_args)
        return run.pytest_on_restored_databases(pytest, pytest_args)
