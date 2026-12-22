"""A slot run's test databases: restored from one DSLR snapshot of the migrated reference, never migrated per run.

Replaying a long migration history can take many minutes. The reference is built once for one fingerprint of
the checkout's migration files, lock file and test dump: the committed test dump restored, the newer migrations
applied, then snapshotted with DSLR. Each run restores its test database and every xdist worker's copy from that
snapshot in seconds, and pytest reuses them. The server's advisory lock on the reference makes one run build it while
the others wait for its snapshot.
"""

import hashlib
import re
import select
import subprocess  # noqa: S404 — runs git and psql from the slot's own PATH, never through a shell
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from uuid import uuid4

from teatree.ticket_database.checkout_pytest import UV_LOCK, VENV
from teatree.utils.run import TextPipe
from teatree.utils.run_database import RunDatabase

#: The key of a worktree's ``extra`` in a run's snapshot holding the ``ci_dump_glob`` its repository declares.
DUMP_GLOB_KEY = "ci_dump_glob"
# Installed packages ship migrations too, so the lock file is part of what the database was built from; so is the dump.
FINGERPRINTED = ("migrations/*.py", "*/migrations/*.py", f":(exclude){VENV}/**")
POSTGRES_IDENTIFIER_BYTES = 63
RUN_MARKER = "_run_"
RUN_DIGITS = 16
RUN_SUFFIX = rf"{RUN_MARKER}[0-9a-f]{{{RUN_DIGITS}}}"
REFERENCE_PREFIX = "t3test_"
FINGERPRINT_DIGITS = 16
REFERENCE_NAME = rf"{REFERENCE_PREFIX}[0-9a-f]{{{FINGERPRINT_DIGITS}}}"
PSQL_TIMEOUT_SECONDS = 12
DROP_TIMEOUT_SECONDS = 60
GIT_TIMEOUT_SECONDS = 30
HOLD_CLOSE_SECONDS = 10
LOCK_PREFIX = "t3-run-tests:"
LOCK_NOTICE_SECONDS = 2
LOST_SESSION = "the database server lost the session that held this run's lock"
WAIT_SECONDS = 100 * 60
LIST_TEST_DATABASES = "SELECT datname FROM pg_database WHERE datname LIKE 'test%'"


def quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def ci_dump(checkout: Path, dump_glob: str) -> Path | None:
    """The checkout's newest committed test dump matching *dump_glob*; ``None`` without a glob or a match."""
    if not dump_glob:
        return None
    return max(checkout.glob(dump_glob), key=lambda dump: (dump.stat().st_mtime_ns, dump.name), default=None)


class TestDatabaseUnavailableError(RuntimeError):
    __test__ = False


class DamagedReferenceError(TestDatabaseUnavailableError):
    pass


def _fingerprinted_files(checkout: Path) -> list[str] | None:
    try:
        listed = subprocess.run(  # noqa: S603 — fixed git arguments from the slot's PATH, no shell
            ["git", "ls-files", "-co", "-z", "--", *FINGERPRINTED],  # noqa: S607 — slot PATH
            cwd=checkout,
            capture_output=True,
            check=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return listed.stdout.decode().split("\0")[:-1]


@dataclass(frozen=True, slots=True)
class MigrationInputs:
    fingerprint: str
    dump: Path | None

    @classmethod
    def read(cls, checkout: Path, dump_glob: str) -> "MigrationInputs":
        files = _fingerprinted_files(checkout)
        if files is None:
            msg = f"the migrations of {checkout} cannot be listed with git, so no reference matches them"
            raise TestDatabaseUnavailableError(msg)
        digest = hashlib.sha256()
        try:
            dump = ci_dump(checkout, dump_glob)
            if dump:
                files.append(str(dump.relative_to(checkout)))
            if (checkout / UV_LOCK).is_file():
                files.append(UV_LOCK)
            else:
                installed = (checkout / VENV).glob("lib/python*/site-packages/**/migrations/*.py")
                files.extend(str(path.relative_to(checkout)) for path in installed)
            for name in sorted(set(files)):
                path = checkout / name
                if not path.exists() and path != dump:
                    continue
                with path.open("rb") as content:
                    digest.update(f"{name}\0{hashlib.file_digest(content, 'sha256').hexdigest()}\n".encode())
        except OSError as exc:
            msg = f"could not read the migration inputs of {checkout}: {exc}"
            raise TestDatabaseUnavailableError(msg) from exc
        return cls(digest.hexdigest(), dump)

    def verify(self, checkout: Path, dump_glob: str) -> None:
        if self != self.read(checkout, dump_glob):
            msg = f"the migrations of {checkout} changed during test database setup"
            raise TestDatabaseUnavailableError(msg)


def migrations_fingerprint(checkout: Path, dump_glob: str) -> str | None:
    try:
        return MigrationInputs.read(checkout, dump_glob).fingerprint
    except TestDatabaseUnavailableError:
        return None


def _first_fields(answer: str) -> list[str]:
    return [line.partition("\t")[0] for line in answer.splitlines() if line]


def _dslr_command() -> list[str]:
    from teatree.utils.django_db import dslr

    if command := dslr.find_dslr_cmd("dslr"):
        return command
    msg = "no DSLR command is installed in this run pod, so no test database can be restored"
    raise TestDatabaseUnavailableError(msg)


def reference_name(fingerprint: str) -> str:
    return f"{REFERENCE_PREFIX}{fingerprint[:FINGERPRINT_DIGITS]}"


def _answer(session: TextPipe, command: str, *, timeout: int | None = None) -> str:
    try:
        session.stdin.write(command)
        session.stdin.flush()
        ready, _, _ = select.select([session.stdout], [], [], PSQL_TIMEOUT_SECONDS if timeout is None else timeout)
        return session.stdout.readline().strip() if ready else ""
    except OSError:
        return ""


def _require_session(session: TextPipe) -> None:
    if _answer(session, "SELECT 1;\n") != "1":
        raise TestDatabaseUnavailableError(LOST_SESSION)


class SlotTestDb:
    def __init__(self, server: RunDatabase, *, name: str, env: Mapping[str, str]) -> None:
        self._connection = ["psql", "-h", server.host, "-p", str(server.port), "-U", server.user]
        self.env = env
        self.server = server
        self.name = name
        self._test_database = f"test_{name}"
        self._family = re.compile(rf"test_{re.escape(name)}(_gw[0-9]+)?")

    def for_run(self) -> "SlotTestDb":
        """A lost lock must never let a still-running pytest write to a successor's restored databases."""
        target = f"{self.name}{RUN_MARKER}{uuid4().hex[:RUN_DIGITS]}"
        return SlotTestDb(self.server, name=target, env=self.env)

    def exclusive(self, say: Callable[[str], None]) -> AbstractContextManager[TextPipe | None]:
        """The session that owns this run's test databases, inherited by pytest until it exits."""
        return self._locked(f"{LOCK_PREFIX}{self._test_database}", say)

    def restore(self, fingerprint: str, workers: int, build: Callable[[str], str], say: Callable[[str], None]) -> None:
        """Restore the run and its workers under the reference lock, replacing a damaged cache once."""
        from teatree.utils.django_db import dslr

        longest = f"{self._test_database}_gw{workers - 1}" if workers else self._test_database
        if len(longest.encode()) > POSTGRES_IDENTIFIER_BYTES:
            msg = f"PostgreSQL would truncate the test database name {longest}"
            raise TestDatabaseUnavailableError(msg)
        reference = reference_name(fingerprint)
        command = _dslr_command()
        with self._locked(reference, say) as locked:
            if not locked:
                msg = f"the database server did not grant this run its lock on the reference {reference}"
                raise TestDatabaseUnavailableError(msg)
            try:
                found = dslr.find_dslr_snapshots(command, self._dslr_env(reference), reference, required=True)
            except dslr.SnapshotListError as exc:
                raise TestDatabaseUnavailableError(str(exc)) from exc
            snapshot = found[0] if found else dslr.dslr_snap_name(reference)
            if found:
                try:
                    self._restore_copies(command, snapshot, workers)
                except DamagedReferenceError:
                    say(f"t3 run tests: replacing the unreadable snapshot {snapshot}")
                else:
                    return
            say(f"t3 run tests: building the migrated reference {reference} once; later runs restore its snapshot")
            with self._built_reference(reference, locked, build) as target:
                if not dslr.take_dslr_snapshot(command, self._dslr_env(target), snapshot):
                    msg = f"DSLR could not snapshot the migrated reference {reference}"
                    raise TestDatabaseUnavailableError(msg)
            self._restore_copies(command, snapshot, workers)

    @contextmanager
    def _built_reference(self, reference: str, locked: TextPipe, build: Callable[[str], str]) -> Generator[str]:
        for may_repair in (True, False):
            target = self._empty_reference(reference)
            try:
                try:
                    cause = build(target)
                except DamagedReferenceError:
                    # The bad archive was discarded. Discard its partial restore before building again.
                    if may_repair:
                        continue
                    raise
                if cause:
                    msg = f"the migrated reference {reference} could not be built: {cause}"
                    raise TestDatabaseUnavailableError(msg)
                _require_session(locked)
                yield target
                return
            finally:
                self._drop(target, locked)

    def _restore_copies(self, command: list[str], snapshot: str, workers: int) -> None:
        from teatree.utils.django_db import dslr

        copies = (f"{self._test_database}_gw{worker}" for worker in range(workers))
        for target in chain((self._test_database,), copies):
            # DSLR drops the target first. A missing target says nothing about snapshot health.
            if not self._create(target) and target not in _first_fields(self._psql(LIST_TEST_DATABASES) or ""):
                msg = f"the server could not prepare the test database {target}"
                raise TestDatabaseUnavailableError(msg)
            restored, environmental, stderr = dslr.restore_ref_from_dslr(command, self._dslr_env(target), snapshot)
            if not restored:
                detail = stderr[-300:] or "no output"
                msg = f"DSLR could not restore {snapshot} into {target}: {detail}"
                if environmental:
                    raise TestDatabaseUnavailableError(msg)
                raise DamagedReferenceError(msg)

    def drop_test_databases(self, holder: TextPipe) -> list[str]:
        """Drop the ticket's test database and its worker copies; the names that stay are returned."""
        _require_session(holder)
        answer = self._psql(LIST_TEST_DATABASES)
        if answer is None:
            return [self._test_database]
        family = sorted(name for name in _first_fields(answer) if self._family.fullmatch(name))
        return [name for name in family if not self._drop(name, holder)]

    def _empty_reference(self, reference: str) -> str:
        # A worktree or an interrupted build may already own the preferred name.
        if self._create(reference):
            return reference
        alternate = reference_name(uuid4().hex)
        if self._create(alternate):
            return alternate
        msg = f"the server could not create an empty database for {reference}"
        raise TestDatabaseUnavailableError(msg)

    @staticmethod
    def _drop(name: str, holder: TextPipe) -> bool:
        statement = f"DROP DATABASE IF EXISTS {quoted(name)}"
        # A separate connection could drop a successor's database after this session lost its lock.
        reply = _answer(holder, f"\\set ON_ERROR_STOP off\n{statement};\n\\echo :ERROR\n", timeout=DROP_TIMEOUT_SECONDS)
        if reply not in {"true", "false"}:
            raise TestDatabaseUnavailableError(LOST_SESSION)
        return reply == "false"

    def _create(self, name: str) -> bool:
        return self._psql(f"CREATE DATABASE {quoted(name)}") is not None

    def _dslr_env(self, database: str) -> dict[str, str]:
        from teatree.utils.django_db import dslr

        return dslr.dslr_env(database, url=self.server.url(database), env=self.env)

    @contextmanager
    def _locked(self, key: str, say: Callable[[str], None]) -> Generator[TextPipe | None]:
        with self._session(f"t3lock_{key}") as session:
            yield session if session and self._lock_answered(session, key, say) else None

    @staticmethod
    def _lock_answered(session: TextPipe, key: str, say: Callable[[str], None]) -> bool:
        query = f"SELECT pg_try_advisory_lock(hashtext({literal(key)}));\n"
        notified = False
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            answer = _answer(session, query)
            if answer != "f":
                return answer == "t"
            if not notified:
                say(f"t3 run tests: waiting for the run that holds {key} to finish")
                notified = True
            time.sleep(LOCK_NOTICE_SECONDS)
        return False

    @contextmanager
    def _session(self, name: str) -> Generator[TextPipe | None]:
        try:
            session = TextPipe.spawn(
                [*self._connection, "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-qAt"],
                env={**self.env, "PGAPPNAME": name},
                # SIGTERM reaches the whole test group. The holder must survive to clean up until stdin closes.
                start_new_session=True,
            )
        except OSError:
            yield None
            return
        try:
            yield session
        finally:
            with suppress(OSError):
                session.stdin.close()
            try:
                session.process.wait(timeout=HOLD_CLOSE_SECONDS)
            except subprocess.TimeoutExpired:
                session.process.kill()
                session.process.wait()
            session.stdout.close()

    def login_refused(self) -> bool:
        result = self._execute("select 1", timeout=PSQL_TIMEOUT_SECONDS)
        return result is not None and "password authentication failed" in result.stderr

    def _psql(self, sql: str, *, timeout: int = PSQL_TIMEOUT_SECONDS) -> str | None:
        result = self._execute(sql, timeout=timeout)
        return result.stdout if result is not None and result.returncode == 0 else None

    def _execute(self, sql: str, *, timeout: int) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(  # noqa: S603 — fixed psql arguments from the slot's PATH, no shell
                [*self._connection, "-d", "postgres", "-Atc", sql],
                env=self.env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
