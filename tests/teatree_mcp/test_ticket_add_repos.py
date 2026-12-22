"""The admin's coordinator adds repositories to a ticket in flight through ``ticket_add_repos``; no coding run does."""

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from django_tasks_db.models import DBTaskResult
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.intake.repo_expansion import provision_added_repos
from teatree.core.models import McpCallAudit, Session, Task, Ticket
from teatree.mcp.access import LOCAL_ADMIN, LOCAL_COLLEAGUE, acting_as, bridged_run_caller, run_caller
from teatree.mcp.run_session import RunSession, serving_run
from teatree.mcp.server import build_server
from teatree.task_queues import tasks_setting
from tests.teatree_mcp._call_tool_result import structured

REASON = "the version pin lives in charts"


class _Acme:
    def repo_project_paths(self) -> dict[str, str]:
        return {}

    def get_workspace_repos(self) -> list[str]:
        return ["billingapi", "charts"]


def _ticket(number: int, **fields: object) -> Ticket:
    return Ticket.objects.create(
        issue_url=f"https://gitlab.com/acme/tracker/-/issues/{number}",
        overlay="acme",
        state=Ticket.State.TESTED,
        repos=["billingapi"],
        extra={"branch": f"{number}-fix"},
        **fields,
    )


def _task(ticket: Ticket, phase: str, **fields: object) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.CLAIMED, **fields)


@override_settings(TASKS=tasks_setting())
class TestTheCoordinatorExpandsATicketInFlight(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.intake.ticket_repos.get_overlay_for_ticket", return_value=_Acme()))
        with patch("teatree.mcp.server.get_all_overlays", return_value={}):
            self.server = build_server()
        self.target = _ticket(7)

    def _call(self, repos: list[str], *, reason: str = REASON) -> Any:
        arguments = {"ticket": str(self.target.pk), "repos": repos, "reason": reason}
        with self.captureOnCommitCallbacks(execute=True):
            return structured(async_to_sync(self.server.call_tool)("ticket_add_repos", arguments))

    def _as_coordinator(self, task: Task) -> RunSession:
        return RunSession([], task.pk, caller_of=bridged_run_caller)

    def test_the_resident_coordinator_expands_another_ticket_in_its_own_name_and_the_call_is_audited(self) -> None:
        coordinator = _task(_ticket(8), "coordinating", slack_origin={"asker_level": "admin"})

        with serving_run(self._as_coordinator(coordinator)):
            outcome = self._call(["charts"])

        self.target.refresh_from_db()
        (entry,) = self.target.extra["repo_expansions"]
        assert outcome == {
            "ticket": self.target.pk,
            "added": ["charts"],
            "repos": ["billingapi", "charts"],
            "provisioning": "queued",
        }
        assert (entry["by"], entry["reason"], entry["repos"]) == (f"task:{coordinator.pk}", REASON, ["charts"])
        audit = McpCallAudit.objects.get(tool="ticket_add_repos")
        assert (audit.caller_key, audit.outcome) == (f"task:{coordinator.pk}", McpCallAudit.Outcome.OK)
        assert REASON in audit.arguments
        assert DBTaskResult.objects.filter(task_path=provision_added_repos.module_path).count() == 1

    def test_a_coding_run_is_refused_on_its_own_ticket_and_writes_nothing(self) -> None:
        coder = _task(self.target, "coding")

        with serving_run(RunSession([], coder.pk, caller_of=run_caller)), pytest.raises(ToolError) as refused:
            self._call(["charts"])

        self.target.refresh_from_db()
        assert "ticket_add_repos refused" in str(refused.value)
        assert self.target.repos == ["billingapi"]
        assert "repo_expansions" not in self.target.extra
        assert not DBTaskResult.objects.exists()
        assert McpCallAudit.objects.get(tool="ticket_add_repos").outcome == McpCallAudit.Outcome.REFUSED

    def test_a_colleague_is_refused(self) -> None:
        with acting_as(LOCAL_COLLEAGUE), pytest.raises(ToolError, match="only an admin may use it"):
            self._call(["charts"])

        self.target.refresh_from_db()
        assert self.target.repos == ["billingapi"]

    def test_an_admin_at_the_console_expands_in_the_name_of_the_caller_the_transport_names(self) -> None:
        with acting_as(LOCAL_ADMIN):
            self._call(["charts"])

        self.target.refresh_from_db()
        assert self.target.extra["repo_expansions"][0]["by"] == LOCAL_ADMIN.key

    def test_an_undeclared_name_is_refused_naming_it_and_nothing_is_recorded(self) -> None:
        with acting_as(LOCAL_ADMIN), pytest.raises(ToolError, match="no-such-repo"):
            self._call(["charts", "no-such-repo"])

        self.target.refresh_from_db()
        assert self.target.repos == ["billingapi"]
        assert not DBTaskResult.objects.exists()

    def test_a_ticket_that_is_not_on_record_is_refused(self) -> None:
        arguments = {"ticket": "999999", "repos": ["charts"], "reason": REASON}

        with acting_as(LOCAL_ADMIN), pytest.raises(ToolError, match="999999"):
            async_to_sync(self.server.call_tool)("ticket_add_repos", arguments)
