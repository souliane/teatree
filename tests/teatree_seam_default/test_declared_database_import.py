"""A repository's declared database is imported by `db refresh` and `db restore-ci` through the one importer."""

import io
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

import teatree.core.overlay_loader as overlay_loader_mod
from teatree.core.models import Ticket, Worktree
from teatree.core.quality_job_route import QualityJobRoute
from teatree.core.runners.worktree_provision import WorktreeProvisionRunner
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils import run_database
from teatree.utils.postgres_login import POSTGRES_HOST_ENV
from tests._control_plane import CONTROL_PLANE
from tests._declared_repos import declaring, entry

SNAPSHOT = "20261215_dev-acme"
DSLR = "/usr/bin/dslr"
CI_DUMP = "ci/schema-dump.sql.gz"


def without_a_database_server() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name not in {run_database.SETTING, POSTGRES_HOST_ENV}}


class DeclaredDatabaseImportTests(TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clone = Path(folder.name) / "clone"
        self.checkout = Path(folder.name) / "checkout"
        for root in (self.clone, self.checkout):
            root.mkdir()
            (root / "manage.py").touch()
        (self.clone / "ci").mkdir()
        (self.clone / CI_DUMP).write_bytes(b"dump")
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/7", variant="acme")
        self.worktree = Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feature",
            state=Worktree.State.PROVISIONED,
            extra={"worktree_path": str(self.checkout), "clone_path": str(self.clone)},
        )
        self.commands: list[tuple[list[str], dict[str, str]]] = []
        self.snapshots = [SNAPSHOT]
        self.snapshot_restore_fails = False

    def _recorded(self, argv: list[str], **options: object) -> CompletedProcess[str]:
        env = options.get("env") or {}
        words = [str(word) for word in argv]
        self.commands.append((words, dict(env)))  # type: ignore[call-overload]
        if words[-1] == "list":
            return CompletedProcess(argv, 0, stdout="".join(f"{name}\n" for name in self.snapshots), stderr="")
        if self.snapshot_restore_fails and words[:2] == [DSLR, "restore"]:
            return CompletedProcess(argv, 1, stdout="", stderr="could not connect to server")
        return CompletedProcess(argv, 0, stdout="0" if words[0] == "psql" else "", stderr="")

    @contextmanager
    def _declared(self, *, committed_dump: bool = True, **database: object) -> Iterator[None]:
        dump = {"ci_dump_glob": CI_DUMP} if committed_dump else {}
        declared = {"reference": "dev-{variant}", **database}
        with (
            declaring([entry("backend", "example-group/backend", database=declared, **dump)]),
            patch.object(overlay_loader_mod, "_discover_overlays", return_value={"test": DefaultOverlay()}),
            patch("teatree.core.management.commands.db.resolve_worktree", return_value=self.worktree),
            patch("teatree.core.worktree.clone_paths.stored_clone_path", return_value=self.clone),
            patch("teatree.utils.django_db.dslr.find_dslr_cmd", return_value=[DSLR]),
            patch("teatree.utils.django_db.importer.runner_prefix", return_value=["python"]),
            patch("teatree.utils.django_db.runner.runner_prefix", return_value=["python"]),
            patch("teatree.utils.run.run_allowed_to_fail", self._recorded),
            patch("teatree.utils.run.run_checked", self._recorded),
            patch("teatree.utils.django_db.importer.run_allowed_to_fail", self._recorded),
            patch("teatree.utils.django_db.helpers.run_allowed_to_fail", self._recorded),
        ):
            yield

    def _ran(self, *words: str) -> list[tuple[list[str], dict[str, str]]]:
        return [(argv, env) for argv, env in self.commands if all(word in argv for word in words)]

    def test_refresh_restores_the_snapshot_copies_the_reference_and_migrates_only_the_ticket_database(self) -> None:
        flags = ["manage.py", "shell", "-c", "seed the flags"]
        with self._declared(migrate_env={"QUEUE_NAME": "backend"}, steps={"seed-flags": flags}):
            call_command("db", "refresh", stdout=io.StringIO(), stderr=io.StringIO())

        ticket_db = self.worktree.db_name
        assert self._ran(DSLR, "restore", SNAPSHOT)
        assert self._ran("createdb", ticket_db, "-T", "dev-acme")
        assert not self._ran("pg_restore")
        reference, ticket = (env for argv, env in self._ran("manage.py", "migrate"))
        assert reference["DATABASE_URL"].endswith("/dev-acme")
        assert ticket["DATABASE_URL"].endswith(f"/{ticket_db}")
        assert reference["QUEUE_NAME"] == ticket["QUEUE_NAME"] == "backend"
        ran = [argv for argv, _ in self.commands]
        ((flag_command, flag_env),) = self._ran("seed the flags")
        assert ran.index(flag_command) > ran.index(self._ran("manage.py", "migrate")[1][0])
        assert flag_command[-4:] == flags
        assert flag_env["DATABASE_URL"] == ticket["DATABASE_URL"]
        assert flag_env["QUEUE_NAME"] == "backend"

    def test_restore_ci_is_refused_while_the_reference_has_a_snapshot(self) -> None:
        said = io.StringIO()
        with self._declared(), redirect_stdout(said), redirect_stderr(said), pytest.raises(SystemExit) as refused:
            call_command("db", "restore-ci", stdout=said, stderr=said)

        assert refused.value.code == 1
        assert f"--dslr-snapshot {SNAPSHOT}" in said.getvalue()
        assert not self._ran("pg_restore")
        assert not self._ran("manage.py", "migrate")

    def test_every_manage_py_of_the_checkout_picks_its_own_settings_and_keeps_the_libpq_login(self) -> None:
        factory = {"DJANGO_SETTINGS_MODULE": "teatree.settings", "PGPASSFILE": "/run/pgpass"}
        with patch.dict(os.environ, factory), self._declared(steps={"seed": ["manage.py", "seed"]}):
            call_command("db", "refresh", stdout=io.StringIO(), stderr=io.StringIO())

        ran = [*self._ran("manage.py", "migrate"), *self._ran("manage.py", "seed")]
        assert len(ran) == 3
        assert [env.get("DJANGO_SETTINGS_MODULE") for _, env in ran] == [None, None, None]
        assert [env.get("PGPASSFILE") for _, env in ran] == ["/run/pgpass"] * 3

    def test_refresh_with_force_still_restores_the_snapshot(self) -> None:
        with self._declared():
            call_command("db", "refresh", "--force", stdout=io.StringIO(), stderr=io.StringIO())

        assert self._ran(DSLR, "restore", SNAPSHOT)
        assert not self._ran("pg_restore")

    def test_a_fresh_dump_of_a_declared_database_is_refused_before_any_approval_is_asked(self) -> None:
        said = io.StringIO()
        asked: list[object] = []
        with (
            self._declared(),
            patch("teatree.core.management.commands.db.require_approval", lambda *a, **kw: asked.append(a)),
            redirect_stdout(said),
            redirect_stderr(said),
            pytest.raises(SystemExit) as refused,
        ):
            call_command("db", "refresh", "--fresh-dump", "--force", stdout=said, stderr=said)

        assert refused.value.code == 1
        assert asked == []
        assert "no remote database" in said.getvalue()
        assert not self._ran(DSLR)
        assert not self._ran("manage.py", "migrate")

    def test_a_slow_provision_restores_no_committed_dump_past_a_snapshot_whose_restore_fails(self) -> None:
        self.snapshot_restore_fails = True
        restored: list[str] = []
        said = io.StringIO()
        with (
            self._declared(),
            patch("teatree.utils.db.db_restore", lambda _reference, dump: restored.append(dump)),
            redirect_stdout(said),
            redirect_stderr(said),
        ):
            assert DefaultOverlay().db_import(self.worktree, slow_import=True) is False

        assert self._ran(DSLR, "restore", SNAPSHOT)
        assert restored == []
        assert f"--dslr-snapshot {SNAPSHOT}" in said.getvalue()

    def test_restore_ci_of_a_repository_without_a_dump_or_a_snapshot_never_migrates_a_fresh_reference(self) -> None:
        self.snapshots = []
        restored: list[str] = []
        said = io.StringIO()
        with (
            self._declared(committed_dump=False),
            patch("teatree.utils.db.db_restore", lambda _reference, dump: restored.append(dump)),
            redirect_stdout(said),
            redirect_stderr(said),
            pytest.raises(SystemExit) as refused,
        ):
            call_command("db", "restore-ci", stdout=said, stderr=said)

        assert refused.value.code == 1
        assert restored == []
        assert not self._ran("manage.py", "migrate")
        assert not self._ran(DSLR, "snapshot")
        assert "declares no ci_dump_glob" in said.getvalue()

    def test_a_control_plane_role_that_names_the_shared_server_leaves_the_database_to_the_run_pods(self) -> None:
        role = {**without_a_database_server(), **CONTROL_PLANE, POSTGRES_HOST_ENV: "db"}
        with self._declared(), patch.dict(os.environ, role, clear=True):
            refused = WorktreeProvisionRunner(self.worktree, overlay=DefaultOverlay())._checkout_work_refusal(
                str(self.checkout)
            )

        assert refused == ""

    def test_a_control_plane_role_that_names_no_server_refuses_naming_what_is_missing(self) -> None:
        with self._declared(), patch.dict(os.environ, {**without_a_database_server(), **CONTROL_PLANE}, clear=True):
            refused = WorktreeProvisionRunner(self.worktree, overlay=DefaultOverlay())._checkout_work_refusal(
                str(self.checkout)
            )

        assert POSTGRES_HOST_ENV in refused
        assert run_database.SETTING in refused

    def test_a_clone_that_cannot_be_found_is_named(self) -> None:
        said = io.StringIO()
        with (
            self._declared(),
            patch("teatree.core.worktree.clone_paths.resolve_clone_path", return_value=None),
            redirect_stderr(said),
            pytest.raises(SystemExit),
        ):
            call_command("db", "refresh", stdout=said, stderr=said)

        assert "no clone of backend" in said.getvalue()

    def test_a_declared_database_leaves_the_quality_jobs_to_the_run_pods(self) -> None:
        with (
            self._declared(),
            patch.object(overlay_loader_mod, "get_overlay_for_worktree", return_value=DefaultOverlay()),
        ):
            assert DefaultOverlay().db_import_strategy(self.worktree) is not None
            refused = QualityJobRoute.services_refusal("the push-gate checks", self.checkout)

        assert refused == ""

    def test_a_repository_that_declares_no_database_has_nothing_to_import(self) -> None:
        said = io.StringIO()
        with (
            declaring([entry("backend", "example-group/backend")]),
            patch.object(overlay_loader_mod, "_discover_overlays", return_value={"test": DefaultOverlay()}),
            patch("teatree.core.management.commands.db.resolve_worktree", return_value=self.worktree),
            pytest.raises(SystemExit),
        ):
            call_command("db", "refresh", stdout=said, stderr=said)

        assert "No DB import strategy" in said.getvalue()
