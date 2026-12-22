"""A landed mutation is attributed to its sweep run, and a failure to say so never undoes the write."""

import logging
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.issue_writes.sweep_attribution import SweepScopeRefusedError, record_sweep_change
from teatree.core.modelkit.phases import BACKLOG_SWEEP_PHASE
from teatree.core.models import TicketSweepRun
from teatree.core.send_proxy import route_forge_write
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from tests._declared_repos import declaring, entry
from tests.factories import TaskFactory

ISSUE = "https://gitlab.com/team/project/-/issues/7"


class TestRecordSweepChange(TestCase):
    def test_the_url_is_recorded_once_against_the_active_run(self) -> None:
        run = TicketSweepRun.objects.begin(source="interactive")

        record_sweep_change(run.run_id, ISSUE)
        record_sweep_change(run.run_id, ISSUE)

        run.refresh_from_db()
        assert run.changed_urls == [ISSUE]

    def test_with_no_active_run_nothing_is_recorded(self) -> None:
        with patch.object(TicketSweepRun.objects, "record_change") as record:
            record_sweep_change("", ISSUE)

        record.assert_not_called()

    def test_a_run_that_cannot_record_is_logged_and_never_raises(self) -> None:
        with self.assertLogs("teatree.core.issue_writes.sweep_attribution", level=logging.WARNING) as logs:
            record_sweep_change("no-such-run", ISSUE)

        assert any(ISSUE in line and "no-such-run" in line for line in logs.output)


class TestTheLoopSweepScopeReadsTheRepositoryAsTheForgeWriteDoes(TestCase):
    def _write_as_a_backlog_sweep(self, repo: str, *, run_open: bool = True) -> str:
        task = TaskFactory(phase=BACKLOG_SWEEP_PHASE)
        if run_open:
            TicketSweepRun.objects.begin(source="loop", task=task)
        with (
            declaring(
                [
                    entry("factory", "org/factory", actions=["read", "write_issue", "comment", "sweep_issues"]),
                    entry("product", "org/repo"),
                ],
                factory_repo="factory",
            ),
            scoped_environ({RUN_TASK_ENV: str(task.pk)}),
        ):
            return route_forge_write(forge="gitlab", repo=repo, text="", action="ticket_comment", target=repo)

    def test_a_host_qualified_factory_repository_is_in_the_scope(self) -> None:
        assert self._write_as_a_backlog_sweep("gitlab.com/org/factory") == ""

    def test_a_write_in_the_scope_is_refused_while_the_task_has_no_open_run(self) -> None:
        with pytest.raises(SweepScopeRefusedError, match="under the open run its task began"):
            self._write_as_a_backlog_sweep("org/factory", run_open=False)

    def test_a_host_qualified_product_repository_and_a_malformed_one_are_refused(self) -> None:
        for repo in ("gitlab.com/org/repo", "factory"):
            with pytest.raises(SweepScopeRefusedError):
                self._write_as_a_backlog_sweep(repo)
