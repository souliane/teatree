"""A slot with no database still finds its worktree: the worker writes the run's ticket and checkouts as a JSON snapshot."""

import json
import os
import stat
import tempfile
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agent_sandbox import run_context
from teatree.config.e2e_repo import E2ERepo
from teatree.config.loader import load_e2e_repos
from teatree.config.run_snapshot import RUN_CONTEXT_SETTING
from teatree.core.intake.resolve import resolve_worktree
from teatree.core.management.commands._e2e_run_workitem import WorkItemRunRequest, run_work_item
from teatree.core.models import Ticket, Worktree
from teatree.seam_default.overlay import DefaultOverlay
from teatree.ticket_database.slot_test_db import DUMP_GLOB_KEY
from teatree.ticket_database.suite_server import TEST_DATABASE_ENV_KEY, declared_variables
from tests._control_store import bound_control_store
from tests._declared_repos import declaring, entry

OVERLAY = "t3-teatree"
DUMP_GLOB = "ci/schema-dump.*sql.gz"
FACTORY_REPO = entry("example-factory", "example-group/example-factory")


def _ticket_with_worktree(path: Path, *, extra: dict[str, object] | None = None) -> tuple[Ticket, Worktree]:
    ticket = Ticket.objects.create(
        overlay=OVERLAY, issue_url="https://example.test/work_items/102", extra={"note": "n"}
    )
    worktree = Worktree.objects.create(
        ticket=ticket,
        overlay=OVERLAY,
        repo_path="example-factory",
        branch="102-feat-first-thing",
        db_name="wt102",
        extra={"worktree_path": str(path), **(extra or {})},
    )
    return ticket, worktree


def _declared_suites(**suites: dict[str, str]) -> AbstractContextManager[object]:
    named = [E2ERepo(name=name, branch="main", **fields) for name, fields in suites.items()]
    return patch("teatree.seam_default.e2e_repo.load_e2e_repos", return_value=named)


def _worktree_extra(snapshot: Path) -> dict[str, object]:
    (fields,) = [e["fields"] for e in json.loads(snapshot.read_text(encoding="utf-8")) if e["model"] == "core.worktree"]
    return fields["extra"]


class TestTheSnapshot(TestCase):
    def setUp(self) -> None:
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = self.scratch / "workspaces" / "102" / "example-factory"
        (self.checkout / "tests").mkdir(parents=True)

    def _snapshot(self, ticket: Ticket) -> Path:
        return run_context.write_run_context(self.scratch / "runs", ticket)

    def test_a_directory_inside_the_checkout_resolves_to_its_worktree_with_no_query(self) -> None:
        ticket, worktree = _ticket_with_worktree(self.checkout)
        context = run_context.load(self._snapshot(ticket))

        with self.assertNumQueries(0):
            found = context.worktree_for(str(self.checkout / "tests"))

            assert found is not None
            assert (found.pk, found.repo_path, found.branch, found.db_name) == (
                worktree.pk,
                "example-factory",
                "102-feat-first-thing",
                "wt102",
            )
            assert found.worktree_path == str(self.checkout)
            assert found.ticket.issue_url == "https://example.test/work_items/102"

    def test_the_run_reads_the_browser_suite_its_instance_declares(self) -> None:
        suite = {"url": "https://github.com/acme/shop.git", "runner": "project", "e2e_dir": "e2e/shop"}
        ticket, _worktree = _ticket_with_worktree(self.checkout)
        assert run_context.e2e_config_in_run() is None
        with _declared_suites(shop=suite):
            snapshot = self._snapshot(ticket)
            declared = DefaultOverlay().get_e2e_config()

        with patch.dict(os.environ, {run_context.RUN_CONTEXT_SETTING: str(snapshot)}), self.assertNumQueries(0):
            assert DefaultOverlay().get_e2e_config() == declared
            assert declared["test_dir"] == "e2e/shop"

    def test_a_run_tests_its_own_ticket_in_its_checkout_and_no_other(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)
        given = {run_context.RUN_CONTEXT_SETTING: str(self._snapshot(ticket)), "T3_ORIG_CWD": str(self.checkout)}
        ran: list[str] = []
        said: list[str] = []

        def suite(artifacts: str) -> str:
            ran.append(artifacts)
            return "E2E passed."

        with patch.dict(os.environ, given), self.assertNumQueries(0):
            for named in (str(ticket.pk), "102", ticket.issue_url):
                request = WorkItemRunRequest(work_item=named, at="", test_path="", target="local")
                assert run_work_item(request, dispatch=suite, write_err=said.append) == "E2E passed."
            with pytest.raises(SystemExit):
                run_work_item(replace(request, work_item="103"), dispatch=suite, write_err=said.append)

        assert len(ran) == 3
        assert all(Path(artifacts).is_relative_to(self.checkout.parent) for artifacts in ran)
        assert "record-e2e-run" in said[0]
        assert "tests its own ticket" in said[-1]

    def test_a_run_of_an_instance_without_a_browser_suite_has_none(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)
        with _declared_suites():
            snapshot = self._snapshot(ticket)

        with patch.dict(os.environ, {run_context.RUN_CONTEXT_SETTING: str(snapshot)}):
            assert DefaultOverlay().get_e2e_config() == {}

    def test_a_checkout_alias_resolves_to_the_same_worktree(self) -> None:
        alias = self.scratch / "checkout-alias"
        alias.symlink_to(self.checkout, target_is_directory=True)
        ticket, worktree = _ticket_with_worktree(alias)
        context = run_context.load(self._snapshot(ticket))

        with self.assertNumQueries(0):
            found = context.worktree_for(str(self.checkout / "overlay"))

        assert found is not None
        assert found.pk == worktree.pk

    def test_a_directory_outside_every_checkout_resolves_to_nothing(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)

        assert run_context.load(self._snapshot(ticket)).worktree_for(str(self.scratch)) is None

    def test_the_deepest_checkout_wins_when_one_holds_another(self) -> None:
        ticket, _outer = _ticket_with_worktree(self.checkout)
        inner = self.checkout / "nested" / "teatree"
        inner.mkdir(parents=True)
        Worktree.objects.create(
            ticket=ticket, overlay=OVERLAY, repo_path="teatree", branch="x", extra={"worktree_path": str(inner)}
        )

        found = run_context.load(self._snapshot(ticket)).worktree_for(str(inner / "src"))

        assert found is not None
        assert found.repo_path == "teatree"

    def test_a_long_outer_alias_preserves_nested_checkout_precedence(self) -> None:
        alias = self.scratch / "aliases" / "long" / "outer" / "checkout" / "reference"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.checkout, target_is_directory=True)
        ticket, _outer = _ticket_with_worktree(alias)
        inner = self.checkout / "nested"
        inner.mkdir()
        nested = Worktree.objects.create(
            ticket=ticket, overlay=OVERLAY, repo_path="nested", branch="nested", extra={"worktree_path": str(inner)}
        )

        found = run_context.load(self._snapshot(ticket)).worktree_for(str(inner / "src"))

        assert found is not None
        assert found.pk == nested.pk

    def test_a_value_named_like_a_secret_is_left_out_of_the_snapshot(self) -> None:
        ticket, _worktree = _ticket_with_worktree(
            self.checkout, extra={"gitlab_token": "glpat-leak", "nested": {"api_key": "k", "keep": "me"}}
        )

        text = self._snapshot(ticket).read_text(encoding="utf-8")

        assert "glpat-leak" not in text
        assert '"api_key"' not in text
        assert '"keep"' in text

    def test_the_snapshot_is_world_readable_and_never_writable_so_a_slot_can_read_and_not_change_it(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)

        mode = stat.S_IMODE(self._snapshot(ticket).stat().st_mode)

        assert mode == 0o444

    def test_a_worktree_carries_the_test_dump_its_declared_repository_commits_and_its_row_is_left_as_it_was(
        self,
    ) -> None:
        ticket, worktree = _ticket_with_worktree(self.checkout)

        with declaring([{**FACTORY_REPO, "ci_dump_glob": DUMP_GLOB}]):
            snapshot = self._snapshot(ticket)

        assert _worktree_extra(snapshot)[DUMP_GLOB_KEY] == DUMP_GLOB
        assert DUMP_GLOB_KEY not in Worktree.objects.get(pk=worktree.pk).extra

    def test_the_run_reads_the_instance_s_e2e_suites_from_its_snapshot(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)
        suite = {"url": "https://github.com/acme/shop.git", "runner": "project", "targets": ["local"]}
        store = bound_control_store(self)
        store.set_setting("e2e_repos", {"shop": suite})
        snapshot = self._snapshot(ticket)
        store.empty()

        with patch.dict(os.environ, {RUN_CONTEXT_SETTING: str(snapshot)}):
            (declared,) = load_e2e_repos()

        assert (declared.name, declared.runner, declared.targets) == ("shop", "project", ("local",))
        assert "e2e_repos" not in Ticket.objects.get(pk=ticket.pk).extra

    def test_a_worktree_carries_the_variable_its_repository_s_suite_reads_its_server_from(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)

        with declaring([{**FACTORY_REPO, "test_database_env": "SUITE_DB_URL"}]):
            snapshot = self._snapshot(ticket)

        assert _worktree_extra(snapshot)[TEST_DATABASE_ENV_KEY] == "SUITE_DB_URL"
        assert declared_variables(snapshot) == {"SUITE_DB_URL"}

    def test_a_worktree_whose_repository_declares_no_dump_carries_none(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)

        with declaring([FACTORY_REPO]):
            snapshot = self._snapshot(ticket)

        assert DUMP_GLOB_KEY not in _worktree_extra(snapshot)

    def test_a_row_that_cannot_be_read_leaves_the_dump_out_and_the_run_still_gets_its_snapshot(self) -> None:
        ticket, _worktree = _ticket_with_worktree(self.checkout)

        with declaring([{**FACTORY_REPO, "ci_dump_glob": DUMP_GLOB}], readable=False):
            snapshot = self._snapshot(ticket)

        assert DUMP_GLOB_KEY not in _worktree_extra(snapshot)


class TestTheSnapshotLivesAsLongAsTheRun(TestCase):
    def test_it_is_gone_with_the_run_though_its_directory_was_made_read_only(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        ticket, _worktree = _ticket_with_worktree(scratch / "checkout")

        with run_context.run_context_file(scratch / "runs", ticket) as snapshot:
            assert snapshot.is_file()

        assert not snapshot.parent.exists()


class TestWhichSnapshotIsActive:
    def test_with_no_variable_there_is_none_and_the_host_resolves_through_its_database(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(run_context.RUN_CONTEXT_SETTING, raising=False)

        assert run_context.active() is None

    def test_the_variable_names_the_snapshot_the_slot_reads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "run_context.json"
        path.write_text("[]", encoding="utf-8")
        monkeypatch.setenv(run_context.RUN_CONTEXT_SETTING, str(path))

        context = run_context.active()

        assert context is not None
        assert context.worktrees == []

    def test_a_named_snapshot_that_cannot_be_read_is_an_error_not_a_silent_fallback_to_a_missing_database(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(run_context.RUN_CONTEXT_SETTING, str(tmp_path / "absent.json"))

        with pytest.raises(run_context.RunContextError, match=r"absent\.json"):
            run_context.active()

    def test_a_snapshot_that_is_not_one_is_an_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "run_context.json"
        path.write_text(json.dumps({"not": "a snapshot"}), encoding="utf-8")
        monkeypatch.setenv(run_context.RUN_CONTEXT_SETTING, str(path))

        with pytest.raises(run_context.RunContextError, match=r"run_context\.json"):
            run_context.active()


class TestAWorktreeIsResolvedFromTheSnapshotInASlot(TestCase):
    def setUp(self) -> None:
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = self.scratch / "workspaces" / "102" / "example-factory"
        (self.checkout / "overlay").mkdir(parents=True)
        self.ticket, self.worktree = _ticket_with_worktree(self.checkout)

    def _in_a_slot(self) -> None:
        snapshot = run_context.write_run_context(self.scratch / "runs", self.ticket)
        patched = pytest.MonkeyPatch()
        patched.setenv(run_context.RUN_CONTEXT_SETTING, str(snapshot))
        self.addCleanup(patched.undo)

    def test_the_core_resolver_answers_from_the_snapshot_with_no_query(self) -> None:
        self._in_a_slot()

        with self.assertNumQueries(0):
            found = resolve_worktree(str(self.checkout / "overlay"))

        assert (found.pk, found.branch, found.ticket.issue_url) == (
            self.worktree.pk,
            "102-feat-first-thing",
            "https://example.test/work_items/102",
        )

    def test_without_a_snapshot_the_resolver_still_answers_from_the_database(self) -> None:
        found = resolve_worktree(str(self.checkout))

        assert found.pk == self.worktree.pk
