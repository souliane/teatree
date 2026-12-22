"""A slot run's test databases on a server: the migrations fingerprint, the server lock and the drop."""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.ticket_database import slot_test_db
from teatree.ticket_database.slot_test_db import SlotTestDb, ci_dump, migrations_fingerprint
from teatree.utils.run_database import RunDatabase
from tests._slot_fakes import FAKE_PSQL

MIGRATION = "ledger/migrations/0001_initial.py"
DUMP_GLOB = "ci/schema-dump.*sql.gz"
DUMP = "ci/schema-dump.sql.gz"


def git(repo: Path, *args: str) -> None:
    executable = shutil.which("git")
    assert executable
    subprocess.run([executable, "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "example-product"
    (repo / "ledger" / "migrations").mkdir(parents=True)
    (repo / MIGRATION).write_text("operations = []\n", encoding="utf-8")
    (repo / "ledger" / "models.py").write_text("MODEL = 1\n", encoding="utf-8")
    (repo / "uv.lock").write_text("lock = 1\n", encoding="utf-8")
    (repo / "ci").mkdir()
    (repo / DUMP).write_bytes(b"a dump")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    return repo


class TestMigrationsFingerprint:
    def test_it_is_the_same_for_an_unchanged_checkout(self, checkout: Path) -> None:
        assert migrations_fingerprint(checkout, DUMP_GLOB) == migrations_fingerprint(checkout, DUMP_GLOB)

    @pytest.mark.parametrize(
        "change",
        [
            lambda repo: (repo / MIGRATION).write_text("operations = [1]\n", encoding="utf-8"),
            lambda repo: (repo / "ledger" / "migrations" / "0002_new.py").write_text("x = 1\n", encoding="utf-8"),
            lambda repo: (repo / MIGRATION).unlink(),
            lambda repo: (repo / "uv.lock").write_text("lock = 2\n", encoding="utf-8"),
            lambda repo: (repo / DUMP).write_bytes(b"a newer dump"),
            lambda repo: (repo / DUMP).unlink(),
        ],
        ids=[
            "edited migration",
            "new untracked migration",
            "deleted migration",
            "changed lock file",
            "changed dump",
            "deleted dump",
        ],
    )
    def test_it_changes_when_the_migrations_the_lock_file_or_the_dump_do(
        self, checkout: Path, change: Callable[[Path], object]
    ) -> None:
        before = migrations_fingerprint(checkout, DUMP_GLOB)

        change(checkout)

        assert migrations_fingerprint(checkout, DUMP_GLOB) != before

    def test_the_selected_dump_is_part_of_the_key_even_when_the_file_list_is_unchanged(self, checkout: Path) -> None:
        other = checkout / "ci/schema-dump.20261215.sql.gz"
        other.write_bytes(b"second dump")
        os.utime(other, (100, 100))
        before = migrations_fingerprint(checkout, DUMP_GLOB)
        os.utime(checkout / DUMP, (50, 50))
        assert ci_dump(checkout, DUMP_GLOB) == other
        assert migrations_fingerprint(checkout, DUMP_GLOB) != before

    def test_an_ignored_dump_cannot_seed_two_snapshots_under_the_same_key(self, checkout: Path) -> None:
        (checkout / ".gitignore").write_text("*.sql.gz\n", encoding="utf-8")
        os.utime(checkout / DUMP, (50, 50))
        ignored = checkout / "ci/schema-dump.local.sql.gz"
        ignored.write_bytes(b"first dump")
        before = migrations_fingerprint(checkout, DUMP_GLOB)
        ignored.write_bytes(b"second dump")
        assert migrations_fingerprint(checkout, DUMP_GLOB) != before

    def test_it_reads_the_working_tree_not_the_index(self, checkout: Path) -> None:
        git(checkout, "add", MIGRATION)
        before = migrations_fingerprint(checkout, DUMP_GLOB)

        (checkout / MIGRATION).write_text("operations = [1]\n", encoding="utf-8")

        assert migrations_fingerprint(checkout, DUMP_GLOB) != before

    def test_it_ignores_a_stray_file_whose_name_only_resembles_the_dump(self, checkout: Path) -> None:
        before = migrations_fingerprint(checkout, DUMP_GLOB)

        (checkout / "ci" / "schema-dumpX.sql.gz").write_bytes(b"stray")

        assert migrations_fingerprint(checkout, DUMP_GLOB) == before

    def test_a_dump_its_repository_does_not_declare_is_no_part_of_it(self, checkout: Path) -> None:
        before = migrations_fingerprint(checkout, "")

        (checkout / DUMP).write_bytes(b"a newer dump")

        assert migrations_fingerprint(checkout, "") == before

    def test_it_ignores_other_files_and_ignored_directories(self, checkout: Path) -> None:
        installed = checkout / ".venv" / "lib" / "site-packages" / "celery" / "migrations"
        installed.mkdir(parents=True)
        before = migrations_fingerprint(checkout, DUMP_GLOB)

        (installed / "0001_initial.py").write_text("x = 1\n", encoding="utf-8")
        (checkout / "ledger" / "models.py").write_text("MODEL = 2\n", encoding="utf-8")

        assert migrations_fingerprint(checkout, DUMP_GLOB) == before

    def test_it_is_unknown_outside_a_git_checkout(self, tmp_path: Path) -> None:
        assert migrations_fingerprint(tmp_path, DUMP_GLOB) is None


class TestWhatTheModulesLoad:
    """The shim runs every command. Core's database tooling resolves its data directory on import."""

    @pytest.mark.parametrize("module", ["teatree.ticket_database.slot_test_db", "teatree.agent_sandbox.t3_shim"])
    def test_importing_it_loads_no_core_database_module(self, module: str, tmp_path: Path) -> None:
        code = (
            f"import sys, {module}; print(*sorted(m for m in sys.modules if m.startswith('teatree.utils.django_db')))"
        )

        loaded = subprocess.run(
            [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=60
        )

        assert loaded.stdout.split() == []


class FakeClusterCase:
    @pytest.fixture(autouse=True)
    def _cluster(self, tmp_path: Path) -> Iterator[None]:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        psql = bin_dir / "psql"
        psql.write_text(FAKE_PSQL, encoding="utf-8")
        psql.chmod(0o755)
        self.cluster = tmp_path / "cluster"
        self.cluster.mkdir()
        self.calls = tmp_path / "calls.log"
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_CLUSTER": str(self.cluster),
            "FAKE_CALLS": str(self.calls),
            "PSQL_LOG": str(tmp_path / "psql.log"),
        }
        self.database = self._database(self.env)
        return

    @staticmethod
    def _database(env: dict[str, str]) -> SlotTestDb:
        return SlotTestDb(RunDatabase("db", 5432, "postgres", None, "pw"), name="wt535", env=env)

    def _databases(self) -> set[str]:
        return {entry.name for entry in self.cluster.iterdir() if "." not in entry.name}


class TestDroppingTheTestDatabases(FakeClusterCase):
    def test_the_ticket_s_test_database_and_its_worker_copies_go_and_nothing_else(self) -> None:
        mine = {"test_wt535", "test_wt535_gw0", "test_wt535_gw1"}
        others = {
            "test_wt5350",
            "test_wt536",
            "wt535",
            "dev_acme",
            "dslr_1_20261215_t3test_0123456789abcdef",
        }
        for name in mine | others:
            (self.cluster / name).touch()

        with self.database.exclusive(print) as holder:
            assert holder is not None
            assert self.database.drop_test_databases(holder) == []

        assert self._databases() == others

    def test_a_database_still_in_use_stays_and_is_named(self) -> None:
        for name in ("test_wt535", "test_wt535_gw0"):
            (self.cluster / name).touch()
        (self.cluster / "test_wt535_gw0.busy").touch()

        with self.database.exclusive(print) as holder:
            assert holder is not None
            assert self.database.drop_test_databases(holder) == ["test_wt535_gw0"]

    def test_a_server_that_cannot_be_listed_leaves_everything_and_says_so(self) -> None:
        (self.cluster / "test_wt535").touch()

        with self.database.exclusive(print) as holder:
            assert holder is not None
            self.env["PSQL_EXIT"] = "2"
            assert self.database.drop_test_databases(holder) == ["test_wt535"]
        assert self._databases() == {"test_wt535"}


class TestTheServerLock(FakeClusterCase):
    def _sessions(self) -> list[str]:
        return sorted(entry.name for entry in self.cluster.glob("*.session"))

    def test_the_lock_is_a_session_held_for_the_block_and_ended_after(self) -> None:
        with self.database.exclusive(print) as locked:
            assert locked is not None
            assert self._sessions() == ["t3lock_t3-run-tests:test_wt535.session"]

        assert self._sessions() == []

    def test_a_second_run_waits_until_the_first_has_ended_its_session(self) -> None:
        said: list[str] = []
        with self.database.exclusive(said.append):
            waiting = subprocess.Popen(
                [sys.executable, "-c", _HOLD_A_SECOND_LOCK],
                env={**os.environ, **self.env},
                stdout=subprocess.PIPE,
                text=True,
            )
            with suppress(subprocess.TimeoutExpired):
                waiting.wait(timeout=3)
            assert waiting.poll() is None

        assert waiting.communicate(timeout=30)[0].split() == ["locked"]

    @pytest.mark.parametrize("trouble", ["psql fails", "no psql"])
    def test_a_lock_that_cannot_be_taken_is_reported_and_leaves_nothing_open(self, trouble: str) -> None:
        env = {"psql fails": {"PSQL_EXIT": "2"}, "no psql": {"PATH": str(self.cluster)}}[trouble]

        with self._database({**self.env, **env}).exclusive(print) as locked:
            assert locked is None

        assert self._sessions() == []

    def test_a_busy_holder_never_blocks_a_run_past_the_reference_wait(self) -> None:
        probe = "from teatree.ticket_database import slot_test_db; slot_test_db.WAIT_SECONDS=0.1; "
        with self.database.exclusive(print) as held:
            assert held is not None
            result = subprocess.run(
                [sys.executable, "-c", probe + _HOLD_A_SECOND_LOCK],
                env=self.env,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
        assert result.stdout.split() == ["refused"]

    def test_a_silent_session_refuses_the_run_and_closes(self) -> None:
        probe = "from teatree.ticket_database import slot_test_db; slot_test_db.PSQL_TIMEOUT_SECONDS=0.3; "
        result = subprocess.run(
            [sys.executable, "-c", probe + _HOLD_A_SECOND_LOCK],
            env={**self.env, "SESSION_SILENT": "1"},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert result.stdout.split() == ["refused"]
        assert self._sessions() == []

    def test_a_session_that_outlives_the_end_of_its_input_is_killed_when_the_lock_ends(self) -> None:
        database = self._database({**self.env, "SESSION_LINGERS": "1"})

        with patch.object(slot_test_db, "HOLD_CLOSE_SECONDS", 0.3), database.exclusive(print) as locked:
            assert locked is not None
            pid = int((self.cluster / "t3lock_t3-run-tests:test_wt535.session").read_text(encoding="utf-8"))

        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


_HOLD_A_SECOND_LOCK = (
    "import os; from teatree.ticket_database.slot_test_db import SlotTestDb; "
    "from teatree.utils.run_database import RunDatabase; "
    "db = SlotTestDb(RunDatabase('db', 5432, 'u', None, 'pw'), name='wt535', env=dict(os.environ)); "
    "ctx = db.exclusive(lambda _: None); print('locked' if ctx.__enter__() else 'refused', flush=True); "
    "ctx.__exit__(None, None, None)"
)


class TestCiDump:
    @pytest.mark.parametrize(
        "name",
        ["schema-dump.sql.gz", "schema-dump.16-07-2026.sql.gz"],
        ids=["undated", "dated"],
    )
    def test_it_finds_the_committed_dump_under_either_name(self, tmp_path: Path, name: str) -> None:
        (tmp_path / "ci").mkdir()
        dump = tmp_path / "ci" / name
        dump.write_bytes(b"dump")

        assert ci_dump(tmp_path, DUMP_GLOB) == dump

    def test_it_takes_the_newest_when_there_are_two(self, tmp_path: Path) -> None:
        (tmp_path / "ci").mkdir()
        older = tmp_path / "ci" / "schema-dump.16-07-2026.sql.gz"
        newer = tmp_path / "ci" / "schema-dump.sql.gz"
        older.write_bytes(b"old")
        newer.write_bytes(b"new")
        os.utime(older, (1_000_000_000, 1_000_000_000))

        assert ci_dump(tmp_path, DUMP_GLOB) == newer

    def test_it_is_none_without_a_dump(self, tmp_path: Path) -> None:
        assert ci_dump(tmp_path, DUMP_GLOB) is None

    def test_a_repository_that_declares_no_dump_has_none_whatever_lies_in_its_checkout(self, tmp_path: Path) -> None:
        (tmp_path / "ci").mkdir()
        (tmp_path / DUMP).write_bytes(b"dump")

        assert ci_dump(tmp_path, "") is None

    @pytest.mark.parametrize("name", ["schema-dumpX.sql.gz", "schema-dump_old.sql.gz"])
    def test_a_stray_file_with_a_similar_name_is_not_the_dump(self, tmp_path: Path, name: str) -> None:
        (tmp_path / "ci").mkdir()
        (tmp_path / "ci" / name).write_bytes(b"stray")

        assert ci_dump(tmp_path, DUMP_GLOB) is None
