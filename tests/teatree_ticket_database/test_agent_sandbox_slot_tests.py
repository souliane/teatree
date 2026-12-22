"""The slot runs pytest from the checkout against the ticket database named in the run context."""

import contextlib
import fcntl
import hashlib
import inspect
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agent_sandbox import bridge_client, run_context, slot_tests
from teatree.core.models import Ticket, Worktree
from teatree.ticket_database.database_reclaim import Database, Owner, decide
from teatree.ticket_database.slot_test_db import DUMP_GLOB_KEY, migrations_fingerprint
from teatree.ticket_database.suite_server import TEST_DATABASE_ENV_KEY
from teatree.utils import run_database
from teatree.utils.git_containment.keying import CWD_ROOT_SETTING
from tests._declared_repos import declaring, entry
from tests._slot_fakes import FAKE_CREATEDB, FAKE_DROPDB, FAKE_DSLR, FAKE_PG_RESTORE, FAKE_PSQL, FAKE_UV

OVERLAY = "t3-teatree"
DUMP_GLOB = "ci/schema-dump.*sql.gz"
# A launched run reads the stand-in server's password where the test wrote it, not where a run pod mounts it.
PASSWORD_FILE_FOR_THE_CHILD = "RUN_DATABASE_PASSWORD_FILE_OF_THE_TEST"
POINT_AT_THE_STAND_IN = (
    "import os, sys; from pathlib import Path; from teatree.utils import run_database; "
    f"run_database.PASSWORD_FILE = Path(os.environ['{PASSWORD_FILE_FOR_THE_CHILD}']); "
)
LAUNCH = f"{POINT_AT_THE_STAND_IN}from teatree.agent_sandbox import slot_tests; sys.exit(slot_tests.run(['tests']))"
LAUNCH_THE_SHIM = (
    f"{POINT_AT_THE_STAND_IN}from teatree.agent_sandbox import t3_shim; "
    "sys.exit(t3_shim.main(['teatree', 'run', 'tests', '--', 'tests']))"
)
SERVER = f"{run_database.HOST}:{run_database.PORT}"
HELD_UV = """#!/bin/sh
case " $* " in *" --help "*) echo "  --reuse-db"; echo "  --create-db"; exit 0 ;; esac
printf 'start %s\\n' "$DATABASE_URL" >> "$UV_LOG"
while [ ! -e "$UV_RELEASE" ]; do sleep 0.02; done
printf 'end %s\\n' "$DATABASE_URL" >> "$UV_LOG"
exit "${UV_EXIT:-0}"
"""


class TestPytestArguments:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["teatree", "run", "tests"], []),
            (["run", "tests"], []),
            (["teatree", "run", "tests", "--", "tests/test_a.py", "-k", "b"], ["tests/test_a.py", "-k", "b"]),
            (["teatree", "run", "tests", "tests/test_a.py"], ["tests/test_a.py"]),
            (["teatree", "run", "lint"], None),
            (["teatree", "tool", "verify-gates"], None),
            ([], None),
        ],
    )
    def test_only_run_tests_is_served_here_and_its_pytest_arguments_follow_the_separator(
        self, args: list[str], expected: list[str] | None
    ) -> None:
        assert slot_tests.pytest_arguments(args) == expected


class SlotRunCase(TestCase):
    def setUp(self) -> None:
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(slot_tests, "LOCK_DIRECTORY", self.scratch))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=2))
        self.checkout = self.scratch / "workspaces" / "535" / "example-product"
        (self.checkout / "tests").mkdir(parents=True)
        (self.checkout / "tests" / "test_a.py").touch()
        (self.checkout / "ledger" / "migrations").mkdir(parents=True)
        self.migration = self.checkout / "ledger" / "migrations" / "0001_initial.py"
        self.migration.write_text("operations = []\n", encoding="utf-8")
        (self.checkout / "pytest.ini").write_text("[pytest]\nenv_files =\n    ./.env.test\n", encoding="utf-8")
        self.installed_pytest = self.checkout / ".venv" / "bin" / "pytest"
        self.installed_pytest.parent.mkdir(parents=True)
        self.installed_pytest.touch()
        git = shutil.which("git")
        assert git
        subprocess.run([git, "-C", str(self.checkout), "init", "-q", "-b", "main"], check=True)
        ticket = Ticket.objects.create(overlay=OVERLAY, issue_url="https://example.test/work_items/535")
        Worktree.objects.create(
            ticket=ticket,
            overlay=OVERLAY,
            repo_path="example-product",
            branch="535-feat",
            db_name="wt535",
            extra={"worktree_path": str(self.checkout)},
        )
        product = entry("example-product", "example-group/example-product", ci_dump_glob=DUMP_GLOB)
        with declaring([product]):
            snapshot = run_context.write_run_context(self.scratch / "runs", ticket)
        uv = self.scratch / "bin" / "uv"
        uv.parent.mkdir()
        uv.write_text(FAKE_UV, encoding="utf-8")
        uv.chmod(0o755)
        self.psql = uv.parent / "psql"
        self.psql.write_text(FAKE_PSQL, encoding="utf-8")
        self.psql.chmod(0o755)
        for name, script in (
            ("pg_restore", FAKE_PG_RESTORE),
            ("dropdb", FAKE_DROPDB),
            ("createdb", FAKE_CREATEDB),
            ("dslr", FAKE_DSLR),
        ):
            tool = uv.parent / name
            tool.write_text(script, encoding="utf-8")
            tool.chmod(0o755)
        self.dump = self.checkout / "ci" / "schema-dump.sql.gz"
        self.dump.parent.mkdir()
        self.dump.write_bytes(b"a dump")
        self.psql_log = self.scratch / "psql.log"
        self.log = self.scratch / "uv.log"
        self.cluster = self.scratch / "cluster"
        self.cluster.mkdir()
        self.calls = self.scratch / "calls.log"
        self.password = "drawn-at-the-pod-s-start"
        password_file = self.scratch / "run-database-password"
        password_file.write_text(f"{self.password}\n", encoding="utf-8")
        self.enterContext(patch.object(run_database, "PASSWORD_FILE", password_file))
        self.env = {
            "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
            "UV_LOG": str(self.log),
            "PSQL_LOG": str(self.psql_log),
            "FAKE_CLUSTER": str(self.cluster),
            "FAKE_CALLS": str(self.calls),
            "MIGRATE_LOG": str(self.scratch / "migrate.log"),
            "RESTORE_LOG": str(self.scratch / "restore.log"),
            "PSQL_EXPECTED_PASSWORD": self.password,
            "DSLR_CMD": str(uv.parent / "dslr"),
            slot_tests.RUN_CONTEXT_SETTING: str(snapshot),
            run_database.SETTING: "17",
            PASSWORD_FILE_FOR_THE_CHILD: str(password_file),
        }

    @pytest.fixture(autouse=True)
    def _capture(self, capfd: pytest.CaptureFixture[str]) -> None:
        self.capfd = capfd

    def _run(self, *pytest_args: str, cwd: Path | None = None, **env: str) -> int:
        named = list(pytest_args) or ["tests"]
        return slot_tests.run(named, env={**self.env, **env}, cwd=cwd or self.checkout / "tests")

    def _pytest_arguments(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()[0].split()

    def _events(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    def _reference(self) -> str:
        return f"t3test_{(migrations_fingerprint(self.checkout, DUMP_GLOB) or '')[:16]}"

    def _snapshots(self) -> list[str]:
        return sorted(entry.name for entry in self.cluster.iterdir() if entry.name.startswith("dslr_"))

    def _migrations(self) -> list[str]:
        return [event for event in self._events() if event.startswith("uv ") and " migrate " in f"{event} "]

    def _dump_restores(self) -> list[str]:
        return [event for event in self._events() if event.startswith("pg_restore ") and " -l " not in event]

    def _pytest_ran(self) -> bool:
        return any(event.startswith("uv ") and " pytest " in f"{event} " for event in self._events())

    def _restored_into(self) -> list[str]:
        return [event.rpartition(" on ")[2] for event in self._events() if event.startswith("dslr restore ")]

    @staticmethod
    def _kill_the_process_group_of(launcher: subprocess.Popen[bytes]) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(launcher.pid, signal.SIGKILL)
        launcher.wait()

    def _wait_until(self, condition: Callable[[], bool], *, seconds: int = 60) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, "the condition never became true"
            time.sleep(0.02)

    def _snapshot_naming(self, db_name: str) -> Path:
        entries = json.loads(Path(self.env[slot_tests.RUN_CONTEXT_SETTING]).read_text(encoding="utf-8"))
        for stored in entries:
            if stored["model"].endswith(".worktree"):
                stored["fields"]["db_name"] = db_name
        renamed = self.scratch / f"{db_name}.json"
        renamed.write_text(json.dumps(entries), encoding="utf-8")
        return renamed

    def _hold_runs_open(self) -> Path:
        release = self.scratch / "release"
        self.addCleanup(release.touch)
        (self.scratch / "bin" / "uv").write_text(HELD_UV, encoding="utf-8")
        (self.cluster / f"dslr_1_20261201_{self._reference()}").touch()
        self.env["UV_RELEASE"] = str(release)
        return release

    def _steps_of_the_log(self) -> list[str]:
        lines = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return [line.split()[0] for line in lines]


class TestRunningTheTests(SlotRunCase):
    def test_pytest_runs_in_the_checkout_on_the_ticket_database_as_the_test_tenant(self) -> None:
        status = self._run("tests/test_a.py", "-k", "b", UV_EXIT="5")

        arguments, cwd, database_url, tenant, redis_url, _ = self.log.read_text(encoding="utf-8").splitlines()
        assert status == 5
        assert (
            arguments == "run --no-sync pytest --reuse-db -c pytest.ini -o addopts= -o env_files= tests/test_a.py -k b"
        )
        assert Path(cwd) == self.checkout
        assert database_url == f"postgresql://{run_database.USER}:{self.password}@{SERVER}/wt535"
        assert tenant == slot_tests.TEST_TENANT
        assert redis_url == slot_tests.DEFAULT_REDIS_URL

    def _assert_psql_login_checked(self) -> None:
        arguments, timeout, password_check, *pg_variables = self.psql_log.read_text(encoding="utf-8").splitlines()
        assert arguments == f"-h {run_database.HOST} -p 5432 -U {run_database.USER} -d postgres -Atc select 1"
        assert self.password not in arguments
        assert timeout == "10"
        assert password_check == "password matches"
        assert sorted(pg_variables) == ["PGCONNECT_TIMEOUT", "PGPASSWORD"]

    def test_the_login_probe_discards_all_inherited_libpq_settings(self) -> None:
        status = self._run(
            PGSERVICE="other-service",
            PGPORT="6543",
            PGPASSFILE="/other/passfile",
            PGSSLMODE="require",
            PGOPTIONS="-c search_path=other",
            PGDATABASE="other-db",
            PGHOST="other-host",
            PGUSER="other-user",
            PGPASSWORD="",
            PGCONNECT_TIMEOUT="99",
            PGFUTURESETTING="other-setting",
            UV_EXIT="5",
        )

        assert status == 5
        pg_variables = self.psql_log.read_text(encoding="utf-8").splitlines()[3:]
        assert sorted(pg_variables) == ["PGCONNECT_TIMEOUT", "PGPASSWORD"]
        self._assert_psql_login_checked()

    def test_the_login_probe_uses_the_same_port_as_the_pytest_database_url(self) -> None:
        status = self._run(PGPORT="6543", UV_EXIT="5")

        assert status == 5
        arguments = self.psql_log.read_text(encoding="utf-8").splitlines()[0].split()
        assert arguments[arguments.index("-p") + 1] == "5432"
        assert f"@{SERVER}/" in self._database_url_of_the_run()

    def test_a_login_the_run_s_server_does_not_accept_stops_before_pytest_with_a_plain_next_step(self) -> None:
        status = self._run(PSQL_EXIT="2", PSQL_ERROR="psql: FATAL: password authentication failed")

        said = self.capfd.readouterr()
        assert status == bridge_client.EX_UNAVAILABLE
        assert not self.log.exists()
        assert not self._database_lock_file().exists()
        assert len(said.err.splitlines()) == 1
        assert f"{SERVER} did not accept the run pod's login" in said.err
        assert "report this to the factory" in said.err
        assert self.password not in said.out + said.err
        self._assert_psql_login_checked()

    def test_an_accepted_factory_test_login_proceeds_to_pytest(self) -> None:
        status = self._run(UV_EXIT="5")

        self._assert_psql_login_checked()
        assert status == 5
        assert self.log.exists()

    def _assert_refused_before_pytest(self, status: int) -> None:
        assert status == bridge_client.EX_UNAVAILABLE
        assert "lock on the reference" in self.capfd.readouterr().err
        assert not self._pytest_ran()
        assert not self._migrations()

    def test_a_server_psql_cannot_reach_refuses_the_run_instead_of_migrating_from_scratch(self) -> None:
        for message in ("psql: could not connect to server", "psql: FATAL: Passwort-Authentifizierung fehlgeschlagen"):
            with self.subTest(message=message):
                status = self._run(PSQL_EXIT="2", PSQL_ERROR=message, UV_EXIT="5")

                self._assert_psql_login_checked()
                self._assert_refused_before_pytest(status)

    def test_a_missing_psql_refuses_the_run(self) -> None:
        self.psql.unlink()

        status = self._run(PATH=str(self.psql.parent), UV_EXIT="5")

        self._assert_refused_before_pytest(status)

    def test_a_psql_timeout_on_the_login_probe_still_reaches_the_reference(self) -> None:
        real_run = subprocess.run

        def run_child(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[0] == "psql" and "select 1" in args:
                raise subprocess.TimeoutExpired(args, timeout=10)
            return real_run(args, **kwargs)

        with patch.object(slot_tests.subprocess, "run", side_effect=run_child) as child:
            status = self._run(UV_EXIT="5")

        assert child.call_args_list[0].kwargs["timeout"] <= 15
        assert status == 5
        assert "--reuse-db" in self._pytest_arguments()

    def _launch_a_run(self) -> subprocess.Popen[bytes]:
        launcher = subprocess.Popen(
            [sys.executable, "-c", LAUNCH],
            cwd=self.checkout / "tests",
            env={**os.environ, **self.env, "TMPDIR": str(self.scratch)},
            start_new_session=True,
        )
        self.addCleanup(self._kill_the_process_group_of, launcher)
        return launcher

    def _database_lock_file(self) -> Path:
        digest = hashlib.sha256(f"{SERVER}/wt535".encode()).hexdigest()[:16]
        return self.scratch / f"t3-run-tests-{digest}.lock"

    def _database_is_held(self) -> bool:
        lock_file = self._database_lock_file()
        if not lock_file.exists():
            return False
        with lock_file.open("a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(probe, fcntl.LOCK_UN)
            return False

    def _wait_until_a_second_run_is_held_back(self, second: Future[int]) -> None:
        """The lock is held by the first run, and the second run, given a moment to reach it, has not started."""
        self._wait_until(self._database_is_held)
        time.sleep(1.0)
        assert not second.done()

    def test_a_second_run_on_the_same_database_waits_for_the_first_to_finish(self) -> None:
        release = self._hold_runs_open()
        first = self.pool.submit(self._run)
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        second = self.pool.submit(self._run)

        self._wait_until_a_second_run_is_held_back(second)

        assert self._steps_of_the_log() == ["start"]
        release.touch()
        assert (first.result(timeout=60), second.result(timeout=60)) == (0, 0)
        assert self._steps_of_the_log() == ["start", "end", "start", "end"]
        said = self.capfd.readouterr().err
        assert "waiting" in said
        assert f"{SERVER}/wt535" in said
        assert self.password not in said

    def test_a_run_on_another_database_does_not_wait(self) -> None:
        release = self._hold_runs_open()
        other_name = {slot_tests.RUN_CONTEXT_SETTING: str(self._snapshot_naming("wt536"))}
        first = self.pool.submit(self._run)
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        second = self.pool.submit(self._run, **other_name)

        self._wait_until(lambda: self._steps_of_the_log() == ["start", "start"])

        release.touch()
        assert (first.result(timeout=60), second.result(timeout=60)) == (0, 0)
        assert "waiting" not in self.capfd.readouterr().err

    def test_a_run_whose_launcher_was_killed_keeps_the_database_until_pytest_exits(self) -> None:
        release = self._hold_runs_open()
        launcher = self._launch_a_run()
        self._wait_until(lambda: self._steps_of_the_log() == ["start"], seconds=60)
        launcher.kill()
        launcher.wait()
        second = self.pool.submit(self._run)

        self._wait_until_a_second_run_is_held_back(second)

        assert self._steps_of_the_log() == ["start"]
        release.touch()
        assert second.result(timeout=60) == 0
        assert self._steps_of_the_log() == ["start", "end", "start", "end"]
        assert "waiting" in self.capfd.readouterr().err

    def test_a_run_killed_together_with_its_pytest_holds_nobody_up(self) -> None:
        release = self._hold_runs_open()
        launcher = self._launch_a_run()
        self._wait_until(lambda: self._steps_of_the_log() == ["start"], seconds=60)
        os.killpg(launcher.pid, signal.SIGKILL)
        launcher.wait()
        self._wait_until(lambda: not self._database_is_held())
        release.touch()

        status = self._run()

        assert status == 0
        assert self._steps_of_the_log() == ["start", "start", "end"]
        assert "waiting" not in self.capfd.readouterr().err

    def test_the_database_is_the_run_pod_s_own_server_whatever_host_the_environment_names(self) -> None:
        self._run(POSTGRES_HOST="stack-db", PGHOST="stack-db")

        assert f"@{SERVER}/wt535" in self.log.read_text(encoding="utf-8")
        assert "stack-db" not in self.psql_log.read_text(encoding="utf-8")

    def test_a_pod_without_its_own_server_or_its_password_runs_nothing_and_says_why(self) -> None:
        for case, env in (("no server", {run_database.SETTING: ""}), ("no password", {})):
            with self.subTest(case=case):
                if case == "no password":
                    run_database.PASSWORD_FILE.unlink()

                status = self._run(**env)

                said = self.capfd.readouterr().err
                assert status == bridge_client.EX_UNAVAILABLE
                assert not self.log.exists()
                assert not self.psql_log.exists()
                expected = run_database.COMPONENT if case == "no server" else str(run_database.PASSWORD_FILE)
                assert expected in said

    def test_a_setting_the_instance_declares_for_the_checkout_reaches_pytest(self) -> None:
        self._run(SHOP_QUEUE="slot-queue")

        assert self.log.read_text(encoding="utf-8").splitlines()[5] == "slot-queue"

    def test_a_redis_url_the_slot_sets_is_the_one_pytest_gets(self) -> None:
        self._run(REDIS_URL="redis://stack-redis:6379/1")

        assert self.log.read_text(encoding="utf-8").splitlines()[4] == "redis://stack-redis:6379/1"

    def test_the_password_reaches_pytest_only_through_its_environment(self) -> None:
        self._run()

        said = self.capfd.readouterr()
        arguments = self.log.read_text(encoding="utf-8").splitlines()[0]
        assert self.password not in said.out + said.err + arguments

    def _assert_refused_in_plain_words(self, status: int, *, directory: Path, fact: str, next_step: str) -> None:
        said = self.capfd.readouterr().err
        assert status == bridge_client.EX_USAGE
        assert str(directory) in said
        assert fact in said
        assert next_step in said
        assert not re.search(r"[A-Z]+_[A-Z_]+", said)
        assert "login" not in said
        assert not self.log.exists()

    def test_a_directory_outside_every_checkout_is_refused_and_runs_nothing(self) -> None:
        elsewhere = self.scratch / "elsewhere"
        elsewhere.mkdir()

        status = self._run(cwd=elsewhere)

        self._assert_refused_in_plain_words(
            status,
            directory=elsewhere,
            fact="outside the run's checkouts",
            next_step="change into one of them and run the tests again",
        )

    def test_a_run_with_no_snapshot_is_refused_and_runs_nothing(self) -> None:
        env = {name: value for name, value in self.env.items() if name != slot_tests.RUN_CONTEXT_SETTING}

        status = slot_tests.run([], env=env, cwd=self.checkout)

        self._assert_refused_in_plain_words(
            status, directory=self.checkout, fact="not inside a factory run", next_step="start a new run on the ticket"
        )

    def test_a_snapshot_that_cannot_be_read_is_refused_and_runs_nothing(self) -> None:
        unreadable = self.scratch / "run_context.json"
        unreadable.write_text("not json", encoding="utf-8")

        status = self._run(**{slot_tests.RUN_CONTEXT_SETTING: str(unreadable)})

        self._assert_refused_in_plain_words(
            status, directory=self.checkout, fact="record cannot be read", next_step="start a new run on the ticket"
        )

    def test_a_snapshot_that_names_no_database_is_refused_and_runs_nothing(self) -> None:
        entries = json.loads(Path(self.env[slot_tests.RUN_CONTEXT_SETTING]).read_text(encoding="utf-8"))
        for stored in entries:
            if stored["model"].endswith(".worktree"):
                stored["fields"]["db_name"] = ""
        unnamed = self.scratch / "unnamed.json"
        unnamed.write_text(json.dumps(entries), encoding="utf-8")

        status = self._run(**{slot_tests.RUN_CONTEXT_SETTING: str(unnamed)})

        self._assert_refused_in_plain_words(
            status,
            directory=self.checkout,
            fact="names no database",
            next_step="start a new run on the ticket so it records one",
        )

    def _run_after_blanking_the_name(self, variant: str) -> tuple[int, Worktree]:
        Ticket.objects.update(variant=variant)
        Worktree.objects.update(db_name="")
        snapshot = run_context.write_run_context(self.scratch / "again", Ticket.objects.get())

        status = self._run(**{slot_tests.RUN_CONTEXT_SETTING: str(snapshot)})

        return status, Worktree.objects.get()

    def _database_url_of_the_run(self) -> str:
        return self.log.read_text(encoding="utf-8").splitlines()[2]

    def test_a_row_with_no_database_name_runs_on_the_name_core_builds_for_it(self) -> None:
        status, row = self._run_after_blanking_the_name("")

        assert status == 0
        assert self._database_url_of_the_run().endswith(f"/wt_{row.ticket_id}")
        assert row.db_name == row._build_db_name()

    def test_a_ticket_variant_is_part_of_the_name_the_run_uses(self) -> None:
        status, row = self._run_after_blanking_the_name("b")

        assert status == 0
        assert self._database_url_of_the_run().endswith(f"/wt_{row.ticket_id}_b")
        assert row.db_name == row._build_db_name()

    def test_help_prints_the_usage_and_touches_no_database_checkout_or_lock(self) -> None:
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                status = self._run(flag)

                assert status == 0
                assert "usage: t3 run tests" in self.capfd.readouterr().out
                assert self._events() == []
                assert not self.psql_log.exists()
                assert not self.log.exists()
                assert list(self.scratch.glob("t3-run-tests-*.lock")) == []


class TestASuiteThatMakesItsOwnDatabases(SlotRunCase):
    def setUp(self) -> None:
        super().setUp()
        snapshot = Path(self.env[slot_tests.RUN_CONTEXT_SETTING])
        entries = json.loads(snapshot.read_text(encoding="utf-8"))
        for row in entries:
            if row["model"] == "core.worktree":
                row["fields"]["extra"][TEST_DATABASE_ENV_KEY] = "SUITE_DB_URL"
        own = self.scratch / "own_suite.json"
        own.write_text(json.dumps(entries), encoding="utf-8")
        self.env[slot_tests.RUN_CONTEXT_SETTING] = str(own)

    def test_its_tests_run_on_the_server_it_was_given_with_nothing_restored_before_them(self) -> None:
        assert self._run("tests/test_a.py", SUITE_DB_URL="postgresql://run@127.0.0.1:5432/run") == 0

        assert self._pytest_ran()
        assert self._migrations() == self._dump_restores() == self._snapshots() == []

    def test_a_run_pod_without_a_server_of_its_own_refuses_naming_the_component(self) -> None:
        assert self._run("tests/test_a.py") != 0

        assert not self._pytest_ran()
        said = self.capfd.readouterr().err
        assert "SUITE_DB_URL" in said
        assert run_database.COMPONENT in said


class TestThePytestCommandFollowsTheCheckout(SlotRunCase):
    def test_a_checkout_without_the_django_plugin_runs_plain_pytest_without_preparing_a_template(self) -> None:
        # Run the checkout's actual pytest parser with plugin autoload disabled.
        (self.checkout / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (self.checkout / "tests/test_plain.py").write_text("def test_plain(): assert True\n", encoding="utf-8")
        uv = self.scratch / "bin/uv"
        uv.write_text(
            '#!/bin/sh\ncase "$3" in\npytest) shift 3; exec "$TEST_PYTHON" -m pytest "$@" ;;\nesac\n' + FAKE_UV,
            encoding="utf-8",
        )
        status = self._run("tests/test_plain.py", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", TEST_PYTHON=sys.executable)

        assert status == 0
        assert self._events() == ["psql postgres select 1"]
        assert not list(self.cluster.iterdir())

    def test_a_checkout_whose_pytest_config_declares_no_env_files_gets_no_override_strict_config_would_refuse(
        self,
    ) -> None:
        (self.checkout / "pytest.ini").unlink()
        (self.checkout / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\naddopts = "--strict-config"\n', encoding="utf-8"
        )

        assert self._run("tests/test_a.py") == 0

        assert self._pytest_arguments() == [
            "run",
            "--no-sync",
            "pytest",
            "--reuse-db",
            "--strict-config",
            "-c",
            "pyproject.toml",
            "-o",
            "addopts=",
            "tests/test_a.py",
        ]

    def test_an_installed_pytest_does_not_skip_syncing_the_lock_that_keys_the_reference(self) -> None:
        lock = self.checkout / "uv.lock"
        for version in (1, 2):
            lock.write_text(f"version = {version}\n", encoding="utf-8")
            assert self._run("tests/test_a.py", UV_NO_SYNC="1") == 0
        assert len(self._migrations()) == 2
        assert all(event.startswith("uv run --frozen ") for event in self._events() if event.startswith("uv "))

    def test_an_empty_environment_is_filled_from_the_lock_for_the_migration_and_for_pytest(self) -> None:
        self.installed_pytest.unlink()

        assert self._run("tests/test_a.py") == 0

        uv_calls = [event for event in self._events() if event.startswith("uv ")]
        assert uv_calls == [
            "uv run --frozen python manage.py migrate --noinput",
            "uv run --frozen pytest --reuse-db -c pytest.ini -o addopts= -o env_files= tests/test_a.py",
        ]


class TestTheMigratedReference(SlotRunCase):
    def test_the_first_run_restores_the_dump_migrates_once_snapshots_and_restores_the_run_s_databases(self) -> None:
        assert self._run("tests", "-n", "2") == 0

        assert len(self._dump_restores()) == len(self._migrations()) == 1
        assert self._snapshots() == [name for name in self._snapshots() if name.endswith(f"_{self._reference()}")]
        assert len(self._snapshots()) == 1
        assert not (self.cluster / self._reference()).exists()
        assert self._restored_into() == ["test_wt535", "test_wt535_gw0", "test_wt535_gw1"]
        assert "--reuse-db" in self._pytest_arguments()
        assert "--create-db" not in self._pytest_arguments()

    def test_a_later_run_with_the_same_migrations_restores_in_seconds_and_migrates_nothing(self) -> None:
        self._run("tests", "-n", "2")
        self.calls.unlink()

        assert self._run("tests", "-n", "2") == 0

        assert self._migrations() == []
        assert self._dump_restores() == []
        assert self._restored_into() == ["test_wt535", "test_wt535_gw0", "test_wt535_gw1"]

    def test_two_pods_with_separate_local_servers_migrate_the_same_set_just_once(self) -> None:
        other = self.scratch / "second-cluster"
        other.mkdir()
        self.env[CWD_ROOT_SETTING] = str(self.scratch / "workspaces")
        dump = self.scratch / "bin" / "pg_dump"
        dump.write_text(
            '#!/bin/sh\nfor arg in "$@"; do case "$arg" in --file=*) echo archive > "${arg#--file=}";; esac; done\n',
            encoding="utf-8",
        )
        dump.chmod(0o755)
        restore = self.scratch / "bin" / "pg_restore"
        restore.write_text(
            """#!/bin/sh
case " $* " in
  *" --table=django_migrations "*)
    printf 'COPY public.django_migrations (id, app, name, applied) FROM stdin;\\n1\\tapp\\tinitial\\tdate\\n'
    exit 0 ;;
esac
"""
            + FAKE_PG_RESTORE,
            encoding="utf-8",
        )
        assert self._run() == 0
        assert self._run(FAKE_CLUSTER=str(other)) == 0
        assert len(self._migrations()) == 1
        assert self._restored_into() == ["test_wt535", "test_wt535"]
        assert len(list(other.glob("dslr_*"))) == len(self._snapshots()) == 1

        [archive] = (self.scratch / "workspaces/.teatree/test-references").glob("*.dump")
        archive.write_bytes(b"")
        third = self.scratch / "third-cluster"
        third.mkdir()
        assert self._run(FAKE_CLUSTER=str(third)) == 0
        assert archive.read_bytes() == b"archive\n"
        assert len(self._migrations()) == 2

    def test_a_missing_worker_database_never_triggers_a_rebuild_of_a_good_snapshot(self) -> None:
        assert self._run() == 0
        self.calls.unlink()
        self.log.unlink()
        status = self._run("tests", "-n2", PSQL_CREATE_FAIL="test_wt535_gw1")
        assert status == bridge_client.EX_UNAVAILABLE
        assert "test_wt535_gw1" in self.capfd.readouterr().err
        assert not self._pytest_ran()
        assert len(self._snapshots()) == 1
        assert self._migrations() == []
        assert self._restored_into() == ["test_wt535", "test_wt535_gw0"]
        assert self._run("tests", "-n2") == 0
        assert self._migrations() == []

    def test_a_damaged_snapshot_is_replaced_once_and_the_replacement_is_reused(self) -> None:
        assert self._run() == 0
        [name] = self._snapshots()
        (self.cluster / name).write_bytes(b"damaged")
        assert self._run("tests", "-n2") == 0
        assert len(self._migrations()) == 2
        assert self._run() == 0
        assert len(self._migrations()) == 2
        assert len(self._snapshots()) == 1

    def test_without_a_lock_the_installed_migration_set_keys_the_snapshot(self) -> None:
        (self.checkout / ".gitignore").write_text(".venv/\n", encoding="utf-8")
        installed = self.checkout / ".venv/lib/python3.13/site-packages/example/migrations"
        installed.mkdir(parents=True)
        migration = installed / "0001_initial.py"
        migration.write_text("operations = []\n", encoding="utf-8")
        assert self._run() == 0
        migration.write_text("operations = [1]\n", encoding="utf-8")
        assert self._run() == 0
        assert self._run() == 0
        assert len(self._snapshots()) == len(self._migrations()) == 2

    def test_an_ignored_application_migration_is_still_loaded_by_django(self) -> None:
        (self.checkout / ".gitignore").write_text("ledger/migrations/\n", encoding="utf-8")
        assert self._run() == 0
        self.migration.write_text("operations = [1]\n", encoding="utf-8")
        assert self._run() == 0
        assert len(self._snapshots()) == len(self._migrations()) == 2

    def test_a_changed_migration_builds_the_next_reference_once(self) -> None:
        self._run()
        previous = self._reference()
        self.migration.write_text("operations = [1]\n", encoding="utf-8")
        self.calls.unlink()

        self._run()
        self._run()

        assert self._reference() != previous
        assert len(self._migrations()) == 1
        assert any(name.endswith(f"_{self._reference()}") for name in self._snapshots())

    def test_the_dump_is_restored_into_the_reference_with_the_run_s_login(self) -> None:
        self._run()

        arguments, _, password = (self.scratch / "restore.log").read_text(encoding="utf-8").splitlines()
        assert f"-h {run_database.HOST} -U {run_database.USER} -d {self._reference()}" in arguments
        assert arguments.endswith(str(self.dump))
        assert password == self.password

    def test_the_migration_runs_in_the_checkout_on_the_reference_as_the_test_tenant(self) -> None:
        self._run()

        arguments, directory, url, tenant, _ = (self.scratch / "migrate.log").read_text(encoding="utf-8").splitlines()
        assert arguments == "run --no-sync python manage.py migrate --noinput"
        assert Path(directory).resolve() == self.checkout.resolve()
        assert url == f"postgresql://{run_database.USER}:{self.password}@{SERVER}/{self._reference()}"
        assert tenant == slot_tests.TEST_TENANT

    def test_the_migration_gets_a_placeholder_django_key_the_product_settings_need_outside_pytest(self) -> None:
        self._run(**{slot_tests.DJANGO_KEY_SETTING: "a-key-the-slot-carries"})

        key = (self.scratch / "migrate.log").read_text(encoding="utf-8").splitlines()[4]
        assert key not in {"a-key-the-slot-carries", "unset", ""}

    def test_a_checkout_without_the_dump_migrates_an_empty_reference_once(self) -> None:
        self.dump.unlink()

        assert self._run() == 0
        assert self._run() == 0

        assert self._dump_restores() == []
        assert len(self._migrations()) == 1

    def test_a_dump_the_repository_does_not_declare_is_never_restored(self) -> None:
        entries = json.loads(Path(self.env[slot_tests.RUN_CONTEXT_SETTING]).read_text(encoding="utf-8"))
        for row in entries:
            row["fields"]["extra"].pop(DUMP_GLOB_KEY, None)
        undeclared = self.scratch / "undeclared.json"
        undeclared.write_text(json.dumps(entries), encoding="utf-8")

        assert self._run(**{slot_tests.RUN_CONTEXT_SETTING: str(undeclared)}) == 0

        assert self.dump.exists()
        assert self._dump_restores() == []
        assert len(self._migrations()) == 1

    def _assert_refused_naming(self, status: int, cause: str) -> None:
        said = self.capfd.readouterr().err
        assert status == bridge_client.EX_UNAVAILABLE
        assert cause in said
        assert not self._pytest_ran()
        assert self._snapshots() == []

    def test_a_dump_that_does_not_restore_refuses_the_run_with_the_cause(self) -> None:
        self.capfd.readouterr()

        status = self._run(RESTORE_EXIT="1")

        self._assert_refused_naming(status, self._reference())
        assert self._migrations() == []

    def test_a_migration_that_fails_refuses_the_run_and_leaves_no_snapshot(self) -> None:
        self.capfd.readouterr()

        status = self._run(UV_MIGRATE_EXIT="1")

        self._assert_refused_naming(status, "could not be built")
        assert not (self.cluster / self._reference()).exists()

    def test_changes_during_migration_cannot_publish_the_wrong_snapshot(self) -> None:
        release = self.scratch / "finish-migrate"
        self.addCleanup(release.touch)
        reference = self._reference()
        building = self.pool.submit(self._run, MIGRATE_RELEASE=str(release))
        self._wait_until(lambda: bool(self._migrations()))
        self.migration.write_text("operations = [1]\n", encoding="utf-8")
        release.touch()
        self._assert_refused_naming(building.result(timeout=60), "changed")
        assert not (self.cluster / reference).exists()

    def test_pytest_gets_the_worker_options_validated_before_the_migration(self) -> None:
        config = self.checkout / "pytest.ini"
        config.write_text("[pytest]\naddopts = -n2\n", encoding="utf-8")
        release = self.scratch / "finish-migrate"
        self.addCleanup(release.touch)
        building = self.pool.submit(self._run, MIGRATE_RELEASE=str(release))
        self._wait_until(lambda: bool(self._migrations()))
        config.write_text("[pytest]\naddopts = -n auto --create-db\n", encoding="utf-8")
        release.touch()

        assert building.result(timeout=60) == 0
        assert self._restored_into() == ["test_wt535", "test_wt535_gw0", "test_wt535_gw1"]
        assert "-n2" in self._pytest_arguments()
        assert "addopts=" in self._pytest_arguments()

    def test_a_failed_snapshot_drops_the_reference(self) -> None:
        self._assert_refused_naming(self._run(DSLR_SNAPSHOT_EXIT="1"), "could not snapshot")
        assert not (self.cluster / self._reference()).exists()

    def test_custom_worker_transports_cannot_bypass_the_worker_count(self) -> None:
        assert self._run("tests", "--dist=load", "--tx", "2*popen") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()

    def test_a_failed_snapshot_lookup_never_starts_another_migration(self) -> None:
        status = self._run(DSLR_LIST_EXIT="1")
        self._assert_refused_naming(status, "list")
        assert self._migrations() == []

    def test_a_snapshot_dslr_cannot_restore_refuses_the_run(self) -> None:
        self._run()
        self.log.unlink()
        self.capfd.readouterr()

        status = self._run(DSLR_RESTORE_EXIT="1", DSLR_RESTORE_ERROR="connection refused")

        said = self.capfd.readouterr().err
        assert status == bridge_client.EX_UNAVAILABLE
        assert "test_wt535" in said
        assert not self.log.exists()
        assert self._run() == 0
        assert len(self._migrations()) == 1

    def test_a_path_after_the_option_separator_cannot_override_the_worker_count(self) -> None:
        (self.checkout / "-n0").mkdir()
        assert self._run("-n", "auto", "--", "-n0") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()

    def test_an_xdist_worker_count_only_xdist_knows_is_refused(self) -> None:
        status = self._run("tests", "-n", "auto")

        assert status == bridge_client.EX_USAGE
        assert "-n" in self.capfd.readouterr().err
        assert not self.log.exists()

    def test_a_crashed_worker_cannot_be_replaced_with_an_unprepared_database(self) -> None:
        assert self._run("tests", "-n2", "--max-worker-restart=3") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()
        assert self._run("tests", "-n2") == 0
        assert "--max-worker-restart=0" in self._pytest_arguments()

    def test_every_requested_worker_has_a_restored_database(self) -> None:
        assert self._run("-n17", "tests") == 0
        assert self._restored_into() == ["test_wt535", *(f"test_wt535_gw{i}" for i in range(17))]

    def test_pytest_defaults_count_towards_the_workers_before_the_command_line(self) -> None:
        (self.checkout / "pytest.ini").write_text("[pytest]\naddopts = -n auto\n", encoding="utf-8")
        assert self._run("tests") == bridge_client.EX_USAGE
        assert self._run("tests", PYTEST_ADDOPTS="-n2") == 0
        assert self._restored_into() == ["test_wt535", "test_wt535_gw0", "test_wt535_gw1"]

    def test_nested_config_governs_the_named_tests_and_worker_copies(self) -> None:
        config = self.checkout / "tests" / "pytest.ini"
        for option in ("-n auto", "--create-db"):
            with self.subTest(option=option):
                config.write_text(f"[pytest]\naddopts = {option}\n", encoding="utf-8")
                assert self._run("tests/test_a.py::test_a") == bridge_client.EX_USAGE
        config.write_text("[pytest]\naddopts = -qn2\n", encoding="utf-8")
        assert self._run("tests/test_a.py") == 0
        assert self._restored_into() == ["test_wt535", "test_wt535_gw0", "test_wt535_gw1"]
        assert "tests/pytest.ini" in self._pytest_arguments()
        assert "env_files=" not in self._pytest_arguments()

    def test_defaults_cannot_collect_more_than_the_named_tests(self) -> None:
        for target in (".", "tests", "tests/test_a.py"):
            with self.subTest(target=target):
                assert self._run("tests/test_a.py::test_a", PYTEST_ADDOPTS=target) == bridge_client.EX_USAGE
        (self.checkout / "pytest.ini").write_text("[pytest]\naddopts = -q .\n", encoding="utf-8")
        assert self._run("tests/test_a.py") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()

    def test_a_path_valued_option_in_defaults_does_not_add_collection_targets(self) -> None:
        (self.checkout / "tests/integration").mkdir()
        (self.checkout / "pytest.ini").write_text("[pytest]\naddopts = --ignore tests/integration\n", encoding="utf-8")
        assert self._run("tests/test_a.py", PYTEST_ADDOPTS="--rootdir .") == 0
        assert "tests/integration" in self._pytest_arguments()
        assert self._run("tests/test_a.py", PYTEST_ADDOPTS="--ignore tests/integration tests") == bridge_client.EX_USAGE

    def test_options_in_defaults_cannot_hide_extra_tests(self) -> None:
        for option in ("--new-first", "--plugin-flag"):
            with self.subTest(option=option):
                assert self._run("tests/test_a.py", PYTEST_ADDOPTS=f"{option} tests") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()

    def test_no_option_can_make_pytest_recreate_the_restored_databases(self) -> None:
        assert self._run("tests", "--create-db") == bridge_client.EX_USAGE
        assert self._run("tests", PYTEST_ADDOPTS="--create-db") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()

    def test_a_change_during_restore_keeps_both_snapshots_and_stops_the_outdated_run(self) -> None:
        snapshot = self.cluster / f"dslr_1_20261201_{self._reference()}"
        snapshot.touch()
        for stamp in range(2, 9):
            (self.cluster / f"dslr_{stamp}_20261201_t3test_{stamp:016x}").touch()
        release = self.scratch / "restore-release"
        self.addCleanup(release.touch)
        first = self.pool.submit(self._run, "tests", "-n2", DSLR_RESTORE_RELEASE=str(release))
        self._wait_until(lambda: bool(self._restored_into()))
        self.migration.write_text("operations = [2]\n", encoding="utf-8")
        try:
            assert self._run("tests", **{slot_tests.RUN_CONTEXT_SETTING: str(self._snapshot_naming("wt536"))}) == 0
            assert snapshot.exists()
            for stamp in range(2, 9):
                assert (self.cluster / f"dslr_{stamp}_20261201_t3test_{stamp:016x}").exists()
        finally:
            release.touch()
        assert first.result(timeout=60) == bridge_client.EX_UNAVAILABLE
        assert "changed" in self.capfd.readouterr().err
        assert len([event for event in self._events() if event.startswith("uv ") and " pytest " in event]) == 1

    def test_other_pytest_configs_cannot_replace_the_database_options(self) -> None:
        (self.checkout / "alternate.ini").write_text("[pytest]\naddopts = -n auto --create-db\n", encoding="utf-8")
        for options in (
            ["-qc", "alternate.ini"],
            ["-c", "alternate.ini"],
            ["--config-file=alternate.ini"],
            ["-o", "addopts=-nauto"],
        ):
            with self.subTest(options=options):
                assert self._run("tests", *options) == bridge_client.EX_USAGE
                assert not self.psql_log.exists()

    def test_concurrent_runs_in_two_pods_build_the_reference_once(self) -> None:
        release = self.scratch / "migrate-release"
        self.addCleanup(release.touch)
        self.env["MIGRATE_RELEASE"] = str(release)
        pods = [self.scratch / "pod-a", self.scratch / "pod-b"]
        other = {slot_tests.RUN_CONTEXT_SETTING: str(self._snapshot_naming("wt536"))}
        launchers = []
        for pod, extra in zip(pods, ({}, other), strict=True):
            pod.mkdir()
            launcher = subprocess.Popen(
                [sys.executable, "-c", LAUNCH],
                cwd=self.checkout / "tests",
                env={**os.environ, **self.env, **extra, "TMPDIR": str(pod)},
                start_new_session=True,
            )
            self.addCleanup(self._kill_the_process_group_of, launcher)
            launchers.append(launcher)
        self._wait_until(lambda: len(self._migrations()) == 1)
        time.sleep(2.0)

        release.touch()

        assert [launcher.wait(timeout=60) for launcher in launchers] == [0, 0]
        assert len(self._migrations()) == 1
        assert sorted(self._restored_into()) == ["test_wt535", "test_wt536"]


class TestNamingTheTests(SlotRunCase):
    def test_a_run_that_names_no_test_is_refused_before_any_pytest_or_database_work(self) -> None:
        for arguments in (
            [],
            ["-k", "b", "-n", "2"],
            ["-m", "slow"],
            ["tests/no_such_test.py"],
            ["--disable-warnings", "-k", "tests"],
            ["tests/test_a.py", "."],
            ["--showlocals", ".", "tests/test_a.py"],
            ["--plugin-flag", ".", "tests/test_a.py"],
            ["--cov", "tests"],
            ["-k", "tests"],
            ["--log-file", "tests/test_a.py"],
            [""],
            ["::test_b"],
            ["../"],
        ):
            with self.subTest(arguments=arguments):
                status = slot_tests.run(arguments, env=self.env, cwd=self.checkout / "tests")

                said = self.capfd.readouterr().err
                assert status == bridge_client.EX_USAGE
                assert "name the tests to run; the whole suite is CI's job" in said
                assert not self.log.exists()
                assert not self.psql_log.exists()
                assert self._events() == []

    def test_an_option_cannot_hide_a_first_target_outside_the_checkout(self) -> None:
        outside = self.checkout.parent / "test_sibling.py"
        outside.touch()
        for option in ("--full-trace", "--plugin-flag"):
            with self.subTest(option=option):
                assert self._run(option, str(outside), "tests/test_a.py") == bridge_client.EX_USAGE
        assert not self.psql_log.exists()

    def test_a_possible_plugin_value_cannot_name_a_test_but_affects_the_common_config(self) -> None:
        assert self._run("--plugin-flag", "tests/test_a.py") == bridge_client.EX_USAGE
        (self.checkout / "other").mkdir()
        (self.checkout / "tests/pytest.ini").write_text("[pytest]\naddopts = -n auto\n", encoding="utf-8")
        assert self._run("--plugin-flag", "other", "tests/test_a.py") == 0
        assert "pytest.ini" in self._pytest_arguments()

    def test_a_directory_a_file_or_a_node_id_names_the_tests(self) -> None:
        for arguments in (
            ["tests"],
            ["tests/test_a.py"],
            ["-k", "b", "tests/test_a.py::test_b"],
            ["-ra", "tests/test_a.py"],
            ["-xv", "tests/test_a.py"],
            ["--showlocals", "tests/test_a.py"],
            ["--full-trace", "tests/test_a.py"],
            ["--sw", "tests/test_a.py"],
        ):
            with self.subTest(arguments=arguments):
                assert slot_tests.run(arguments, env=self.env, cwd=self.checkout / "tests") == 0


class TestATerminatedRun(SlotRunCase):
    def test_sigterm_during_the_reference_restore_exits_143_and_leaves_no_snapshot(self) -> None:
        launcher = subprocess.Popen(
            [sys.executable, "-c", LAUNCH_THE_SHIM],
            cwd=self.checkout / "tests",
            env={**os.environ, **self.env, "RESTORE_HANGS": "1", "TMPDIR": str(self.scratch)},
            start_new_session=True,
        )
        self.addCleanup(self._kill_the_process_group_of, launcher)
        self._wait_until(lambda: any(event.startswith("pg_restore") for event in self._events()))

        os.killpg(launcher.pid, signal.SIGTERM)

        assert launcher.wait(timeout=60) == 143
        assert self._snapshots() == []


SHARED_PASSWORD = "p@ss:w/rd"
SHARED_LOGIN = {
    "POSTGRES_USER": "tester",
    "POSTGRES_PASSWORD": SHARED_PASSWORD,
}
ANOTHER_POD = "another-pod"


class TestASharedServerTheRunPodReaches(SlotRunCase):
    def setUp(self) -> None:
        super().setUp()
        del self.env[run_database.SETTING]
        self.env |= {
            "POSTGRES_HOST": "db",
            "POSTGRES_PORT": "5433",
            **SHARED_LOGIN,
            "PSQL_EXPECTED_PASSWORD": SHARED_PASSWORD,
        }

    def _family_left(self) -> list[str]:
        return sorted(
            entry.name
            for entry in self.cluster.iterdir()
            if re.fullmatch(r"test_wt535_run_[0-9a-f]{16}(_gw[0-9]+)?", entry.name)
        )

    def test_a_worktree_named_like_the_missing_reference_survives_the_build(self) -> None:
        existing = self.cluster / self._reference()
        existing.write_bytes(b"worktree")
        assert self._run("tests") == 0
        assert existing.read_bytes() == b"worktree"
        assert len(self._snapshots()) == 1
        assert self._run("tests") == 0
        assert len(self._migrations()) == 1

    def test_a_failed_build_without_a_dump_cleans_only_its_own_database(self) -> None:
        self.dump.unlink()
        existing = self.cluster / self._reference()
        existing.write_bytes(b"worktree")
        assert self._run("tests", UV_MIGRATE_EXIT="1") == bridge_client.EX_UNAVAILABLE
        assert existing.read_bytes() == b"worktree"
        assert [p for p in self.cluster.iterdir() if re.fullmatch(r"t3test_[0-9a-f]{16}", p.name)] == [existing]

    def test_pytest_django_cannot_add_a_tox_suffix_to_the_restored_worker_names(self) -> None:
        uv = self.scratch / "bin/uv"
        uv.write_text(FAKE_UV.replace('built="test_', '[ -z "$TOX_PARALLEL_ENV" ] || exit 6\n  built="test_'))
        assert self._run("tests", "-n2", TOX_PARALLEL_ENV="py313") == 0
        base, first, second = self._restored_into()
        assert (first, second) == (f"{base}_gw0", f"{base}_gw1")
        assert self._family_left() == []

    def test_worker_databases_must_have_distinct_names_on_the_server(self) -> None:
        self.env[slot_tests.RUN_CONTEXT_SETTING] = str(self._snapshot_naming("wt_7_" + "é" * 15))

        assert self._run("tests", "-n", "2") == bridge_client.EX_UNAVAILABLE
        assert "database name" in self.capfd.readouterr().err
        assert not self._restored_into()
        assert not self.log.exists()

    def test_pytest_and_every_psql_call_reach_the_server_and_login_the_pod_env_names(self) -> None:
        status = self._run("tests/test_a.py", UV_EXIT="5")

        arguments, _, password_check, *_ = self.psql_log.read_text(encoding="utf-8").splitlines()
        restore = (self.scratch / "restore.log").read_text(encoding="utf-8").splitlines()[0]
        assert status == 5
        [restored] = self._restored_into()
        assert re.fullmatch(r"test_wt535_run_[0-9a-f]{16}", restored)
        address = self.log.read_text(encoding="utf-8").splitlines()[2]
        assert address == f"postgresql://tester:p%40ss%3Aw%2Frd@db:5433/{restored.removeprefix('test_')}"
        assert arguments == "-h db -p 5433 -U tester -d postgres -Atc select 1"
        assert password_check == "password matches"
        assert f"-h db -U tester -d {self._reference()}" in restore
        assert SHARED_PASSWORD not in self.capfd.readouterr().err

    def test_dslr_logs_in_with_the_run_database_s_password_read_from_its_url(self) -> None:
        password = "p@ss:w%rd"

        assert self._run(DSLR_CHECK_LOGIN="1", POSTGRES_PASSWORD=password, PSQL_EXPECTED_PASSWORD=password) == 0
        [restored] = self._restored_into()
        assert re.fullmatch(r"test_wt535_run_[0-9a-f]{16}", restored)

    def test_a_password_dslr_cannot_read_from_a_url_refuses_the_run_in_dslr_s_own_words(self) -> None:
        assert self._run(DSLR_CHECK_LOGIN="1") == bridge_client.EX_UNAVAILABLE
        said = self.capfd.readouterr().err
        assert "no password supplied" in said
        assert "a character a URL cannot carry" in said
        assert not self.log.exists()

    def test_no_child_of_the_run_gets_the_pod_s_own_django_settings_or_database_password(self) -> None:
        seen = self.scratch / "pod-env-seen"

        assert self._run(DJANGO_SETTINGS_MODULE="teatree.settings", POD_ENV_SEEN=str(seen)) == 0
        started = {event.split()[0] for event in self._events()}
        assert started >= {"uv", "psql", "dslr", "pg_restore"}
        assert not seen.exists(), seen.read_text(encoding="utf-8")

    def test_the_run_drops_the_test_databases_it_used_and_keeps_the_reference_snapshot(self) -> None:
        for case, exit_code in (("passed", "0"), ("failed", "1")):
            with self.subTest(case=case):
                status = self._run("tests", "-n", "2", UV_EXIT=exit_code)

                assert status == int(exit_code)
                assert self._family_left() == []
                assert [name for name in self._snapshots() if name.endswith(f"_{self._reference()}")]

    def test_a_terminated_run_drops_the_test_databases_it_used(self) -> None:
        self._hold_runs_open()
        launcher = subprocess.Popen(
            [sys.executable, "-c", LAUNCH_THE_SHIM],
            cwd=self.checkout / "tests",
            env={**os.environ, **self.env, "TMPDIR": str(self.scratch)},
            start_new_session=True,
        )
        self.addCleanup(self._kill_the_process_group_of, launcher)
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        assert self._family_left() == self._restored_into()

        os.killpg(launcher.pid, signal.SIGTERM)

        assert launcher.wait(timeout=60) == 143
        assert self._family_left() == []

    def test_a_test_database_still_in_use_is_left_and_said_in_one_line(self) -> None:
        release = self._hold_runs_open()
        self.capfd.readouterr()
        first = self.pool.submit(self._run, UV_EXIT="1")
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        [restored] = self._restored_into()
        (self.cluster / f"{restored}.busy").touch()
        release.touch()
        status = first.result(timeout=60)

        said = self.capfd.readouterr().err.splitlines()
        left = [line for line in said if restored in line and "database reclaim" in line]
        assert self._family_left() == [restored]
        assert status == 1
        assert len(left) == 1
        assert SHARED_PASSWORD not in "\n".join(said)

    def test_a_pod_env_naming_only_the_host_logs_in_with_the_shared_server_s_development_login(self) -> None:
        env = {name: value for name, value in self.env.items() if name not in SHARED_LOGIN}

        status = slot_tests.run(["tests"], env={**env, "PSQL_EXPECTED_PASSWORD": "postgres"}, cwd=self.checkout)

        arguments, _, password_check, *_ = self.psql_log.read_text(encoding="utf-8").splitlines()
        assert status == 0
        assert arguments == "-h db -p 5433 -U postgres -d postgres -Atc select 1"
        assert password_check == "password matches"
        assert self.log.read_text(encoding="utf-8").splitlines()[2].startswith("postgresql://postgres:")

    def test_a_port_that_is_not_a_number_runs_nothing_and_names_the_setting(self) -> None:
        status = self._run(POSTGRES_PORT="fifty-four-thirty-three")

        said = self.capfd.readouterr().err
        assert status == bridge_client.EX_UNAVAILABLE
        assert "POSTGRES_PORT" in said
        assert not self.log.exists()
        assert not self.psql_log.exists()

    def test_the_run_drops_only_its_own_test_databases(self) -> None:
        others = ["test_wt5350", "dev-example", "dslr_1797338298_20261215_dev-example"]
        others.append("t3tmpl_0000000000000000")
        for name in others:
            (self.cluster / name).touch()

        assert self._run("tests", "-n", "2") == 0

        assert self._family_left() == []
        assert all((self.cluster / name).exists() for name in others)
        assert [name for name in self._snapshots() if name.endswith(f"_{self._reference()}")]

    def _launch_in_a_pod(self, pod: Path) -> subprocess.Popen[bytes]:
        pod.mkdir(exist_ok=True)
        launcher = subprocess.Popen(
            [sys.executable, "-c", LAUNCH],
            cwd=self.checkout / "tests",
            env={**os.environ, **self.env, "TMPDIR": str(pod)},
            start_new_session=True,
        )
        self.addCleanup(self._kill_the_process_group_of, launcher)
        return launcher

    def test_the_server_lock_outlives_a_killed_launcher_while_its_pytest_still_runs(self) -> None:
        release = self._hold_runs_open()
        first = self._launch_in_a_pod(self.scratch)
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        first.kill()
        first.wait(timeout=60)
        second = self._launch_in_a_pod(self.scratch / ANOTHER_POD)
        self._wait_until(lambda: sum(event.startswith("session t3lock_t3-run-tests:") for event in self._events()) == 2)
        assert sum(event.startswith("lock t3-run-tests:") for event in self._events()) == 1
        release.touch()
        assert second.wait(timeout=60) == 0
        assert self._steps_of_the_log() == ["start", "end", "start", "end"]
        abandoned, landed = self._restored_into()
        assert abandoned != landed
        assert self._family_left() == [abandoned]
        orphan = Database(abandoned, size=1, sessions=0, created=None, comment="")
        active = Owner(terminal=False, kept=True)
        idle = Owner(terminal=False, kept=False)
        assert not decide(orphan, {"wt535": [active]}, now=time.time(), idle_days=0).drop
        assert decide(orphan, {"wt535": [idle]}, now=time.time(), idle_days=0).drop

    def test_losing_the_server_session_never_drops_the_next_pods_databases(self) -> None:
        release = self._hold_runs_open()
        first = self._launch_in_a_pod(self.scratch)
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        session = self.cluster / "t3lock_t3-run-tests:test_wt535.session"
        os.kill(int(session.read_text(encoding="utf-8")), signal.SIGKILL)
        other_release = self.scratch / "second-release"
        self.addCleanup(other_release.touch)
        self.env["UV_RELEASE"] = str(other_release)
        second = self._launch_in_a_pod(self.scratch / ANOTHER_POD)
        self._wait_until(lambda: self._steps_of_the_log() == ["start", "start"])
        previous, current = self._restored_into()
        assert previous != current
        release.touch()
        first.wait(timeout=60)
        assert (self.cluster / current).exists()
        assert first.returncode == bridge_client.EX_UNAVAILABLE
        other_release.touch()
        assert second.wait(timeout=60) == 0
        assert self._family_left() == [previous]

    def test_a_run_in_another_pod_on_the_same_ticket_waits_until_the_first_has_dropped_its_databases(self) -> None:
        release = self._hold_runs_open()
        first = self._launch_in_a_pod(self.scratch)
        self._wait_until(lambda: self._steps_of_the_log() == ["start"])
        second = self._launch_in_a_pod(self.scratch / ANOTHER_POD)

        time.sleep(2.0)

        assert self._steps_of_the_log() == ["start"]
        assert second.poll() is None
        release.touch()
        assert (first.wait(timeout=60), second.wait(timeout=60)) == (0, 0)
        assert self._steps_of_the_log() == ["start", "end", "start", "end"]
        assert self._family_left() == []


class TestTheSlotKeepsNoDatabaseNameOfItsOwn:
    @pytest.mark.parametrize("module", [slot_tests, run_context])
    def test_no_module_of_the_slot_spells_the_name_format(self, module: ModuleType) -> None:
        assert "wt_" not in inspect.getsource(module)


FAKE_NPX = """#!/bin/sh
printf '%s\\n' "$*" > "$NPX_LOG"
pwd >> "$NPX_LOG"
printf '%s\\n' "$NX_NO_CLOUD" "$NX_DAEMON" "${NX_CLOUD_ACCESS_TOKEN-unset}" >> "$NPX_LOG"
printf '%s\\n' "${DJANGO_SETTINGS_MODULE-unset}" >> "$NPX_LOG"
exit "${NPX_EXIT:-0}"
"""


class TestAnNxCheckout:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (["teatree", "run", "tests"], ("test", [])),
            (["teatree", "run", "tests", "--", "shared-util-example"], ("test", ["shared-util-example"])),
            (["run", "lint", "web"], ("lint", ["web"])),
            (["teatree", "run", "backend"], None),
            (["teatree", "run"], None),
            (["teatree", "tool", "verify-gates"], None),
        ],
    )
    def test_run_tests_and_run_lint_name_their_nx_target(
        self, args: list[str], expected: tuple[str, list[str]] | None
    ) -> None:
        assert slot_tests.nx_task(args) == expected

    @pytest.fixture
    def checkout(self, tmp_path: Path) -> Path:
        root = tmp_path / "factory" / "2080" / "example-client"
        (root / "libs" / "shared").mkdir(parents=True)
        (root / "node_modules" / ".bin").mkdir(parents=True)
        (root / "node_modules" / ".bin" / "nx").write_text("", encoding="utf-8")
        (root / "nx.json").write_text("{}", encoding="utf-8")
        return root

    @pytest.fixture
    def env(self, tmp_path: Path) -> dict[str, str]:
        npx = tmp_path / "bin" / "npx"
        npx.parent.mkdir()
        npx.write_text(FAKE_NPX, encoding="utf-8")
        npx.chmod(0o755)
        return {
            "PATH": f"{npx.parent}{os.pathsep}{os.environ['PATH']}",
            "NPX_LOG": str(tmp_path / "npx.log"),
            "NX_CLOUD_ACCESS_TOKEN": "a-cloud-token",
        }

    def test_the_checkouts_own_nx_runs_from_its_root_with_the_cloud_and_daemon_off(
        self, checkout: Path, env: dict[str, str]
    ) -> None:
        status = slot_tests.run_nx("test", ["shared-util-example"], env={**env, "NPX_EXIT": "4"}, cwd=checkout / "libs")

        arguments, cwd, no_cloud, daemon, cloud_token, _ = Path(env["NPX_LOG"]).read_text(encoding="utf-8").splitlines()
        assert status == 4
        assert arguments == "--no-install nx test shared-util-example"
        assert Path(cwd).resolve() == checkout.resolve()
        assert (no_cloud, daemon, cloud_token) == ("true", "false", "")

    def test_nx_does_not_get_the_pod_s_own_django_settings(self, checkout: Path, env: dict[str, str]) -> None:
        slot_tests.run_nx("test", [], env={**env, "DJANGO_SETTINGS_MODULE": "teatree.settings"}, cwd=checkout)

        assert Path(env["NPX_LOG"]).read_text(encoding="utf-8").splitlines()[-1] == "unset"

    def test_it_needs_no_run_record_and_no_database(self, checkout: Path, env: dict[str, str]) -> None:
        assert slot_tests.RUN_CONTEXT_SETTING not in env

        assert slot_tests.run_nx("lint", [], env=env, cwd=checkout) == 0

    def test_a_checkout_without_node_modules_says_to_install_them_and_runs_nothing(
        self, checkout: Path, env: dict[str, str], capfd: pytest.CaptureFixture[str]
    ) -> None:
        (checkout / "node_modules" / ".bin" / "nx").unlink()

        status = slot_tests.run_nx("test", [], env=env, cwd=checkout)

        assert status == bridge_client.EX_UNAVAILABLE
        assert "run `npm ci` there" in capfd.readouterr().err
        assert not Path(env["NPX_LOG"]).exists()

    def test_outside_an_nx_checkout_it_leaves_the_command_to_the_next_route(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        assert slot_tests.run_nx("test", [], env=env, cwd=tmp_path) is None
        assert not Path(env["NPX_LOG"]).exists()
