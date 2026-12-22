"""The approve and clear tools act for a caller that did not make the change, from the records."""

import ast
import asyncio
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.cli.review import operator_target
from teatree.cli.review.mcp_seam import register
from teatree.core.merge import attestation, authorization
from teatree.core.models import MergeClear, OnBehalfApproval, PullRequest, ReviewVerdict, Session, Task, Ticket
from teatree.mcp import review_write_tools
from teatree.mcp.server import build_server
from tests._consented_approve import consented_approve_through, no_consented_approve
from tests.factories import TicketFactory
from tests.teatree_mcp._call_tool_result import payloads as _payloads

_SHA = "a" * 40
_REPO = "acme/widgets"


def _call(tool: str, args: dict[str, Any]) -> Any:
    return _payloads(async_to_sync(build_server().call_tool)(tool, args))[0]


class _BoundMailbox:
    def __init__(self, task: Task) -> None:
        self._pk = task.pk

    async def task_id(self) -> int:
        return self._pk


def _running_as(task: Task):
    return patch("teatree.mcp.review_write_tools.MailboxClient", SimpleNamespace(from_env=lambda: _BoundMailbox(task)))


def _signed_in_as(key: str):
    return patch("teatree.mcp.review_write_tools.current_identity", return_value=key)


def _task_of(ticket: Ticket, agent: str, phase: str) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=agent)
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


def _delivery() -> tuple[Ticket, Task]:
    ticket = cast("Ticket", TicketFactory())
    url = f"https://gitlab.com/{_REPO}/-/merge_requests/7"
    PullRequest.objects.create(ticket=ticket, url=url, repo=_REPO, iid="7")
    return ticket, _task_of(ticket, "coder-1", "coding")


def _verdict(*, reviewer: str = "cold-reviewer", sha: str = _SHA, **fields: Any) -> ReviewVerdict:
    recorded = {
        "verdict": ReviewVerdict.Verdict.MERGE_SAFE,
        "blast_class": MergeClear.BlastClass.LOGIC,
        "gh_verify_result": MergeClear.VerifyResult.GREEN,
        **fields,
    }
    return ReviewVerdict.objects.create(pr_id=7, slug=_REPO, reviewed_sha=sha, reviewer_identity=reviewer, **recorded)


class TestTheApprovalIsForACallerThatDidNotMakeTheChange(TestCase):
    def setUp(self) -> None:
        register()
        self.ticket, self.maker = _delivery()
        self.approved: list[tuple[str, int]] = []
        self.author = "factory-bot"
        self.enterContext(patch.dict("os.environ", {"GITLAB_URL": "https://gitlab.com/api/v4"}))
        self.enterContext(
            patch("teatree.cli.review.operator_action.fetch_mr_author", side_effect=lambda *_: self.author)
        )
        self.enterContext(consented_approve_through(self._record_write))
        OnBehalfApproval.record(f"{_REPO}!7", "approve", "gitlab:operator")

    def _record_write(self, repo: str, mr: int) -> tuple[str, int]:
        self.approved.append((repo, mr))
        return "OK approved", 0

    def _approve(self, task: Task, **arguments: Any) -> dict[str, Any]:
        with _running_as(task):
            return _call("review_approve", {"repo": _REPO, "mr": 7, **arguments})

    def test_the_task_that_made_the_change_cannot_approve_it(self) -> None:
        result = self._approve(self.maker)

        assert result["code"] == 1
        assert "ran work on acme/widgets#7" in result["message"]
        assert self.approved == []

    def test_a_coordinator_that_made_the_merge_request_from_its_own_ticket_cannot_approve_it(self) -> None:
        self.maker.session.visit_phase("shipping", agent_id="coordinator-1")
        coordinator = _task_of(TicketFactory(), "coordinator-1", "coordinating")

        result = self._approve(coordinator)

        assert (result["code"], "ran work on" in result["message"]) == (1, True)
        assert self.approved == []

    def test_a_maker_role_cannot_approve_a_change_it_did_not_make(self) -> None:
        other = _task_of(TicketFactory(), "coding-agent", "coding")

        assert "maker or loop role" in self._approve(other)["message"]
        assert self.approved == []

    def test_a_signed_in_person_who_authored_the_merge_request_cannot_approve_it(self) -> None:
        with _signed_in_as("gitlab:Factory-Bot"):
            result = _call("review_approve", {"repo": _REPO, "mr": 7})

        assert (result["code"], "authored acme/widgets#7" in result["message"]) == (1, True)
        assert self.approved == []

    def test_an_author_the_forge_cannot_name_refuses_the_approval(self) -> None:
        reviewer = _task_of(TicketFactory(), "cold-reviewer", "reviewing")
        self.author = ""

        result = self._approve(reviewer)

        assert (result["code"], "could not be read" in result["message"]) == (1, True)
        assert self.approved == []

    def test_an_independent_reviewer_approves_through_the_operator_route(self) -> None:
        reviewer = _task_of(TicketFactory(), "cold-reviewer", "reviewing")

        result = self._approve(reviewer, forge="gitlab")

        assert result == {"message": "OK approved", "code": 0}
        assert self.approved == [(_REPO, 7)]

    def test_a_signed_in_person_who_is_not_the_author_approves(self) -> None:
        with _signed_in_as("gitlab:operator"):
            result = _call("review_approve", {"repo": _REPO, "mr": 7})

        assert result["code"] == 0

    def test_a_caller_the_server_cannot_identify_is_refused(self) -> None:
        result = _call("review_approve", {"repo": _REPO, "mr": 7})

        assert (result["code"], "not identified" in result["message"]) == (1, True)
        assert self.approved == []

    def test_the_consent_is_spent_only_for_its_exact_repo_merge_request_and_forge(self) -> None:
        self.enterContext(no_consented_approve())
        reviewer = _task_of(TicketFactory(), "cold-reviewer", "reviewing")
        wrong = (("acme/other", 7, ""), (_REPO, 8, ""), (_REPO, 7, "github"))

        with _running_as(reviewer):
            results = {
                key: _call("review_approve", dict(zip(("repo", "mr", "forge"), key, strict=True))) for key in wrong
            }

        assert {key: result["code"] for key, result in results.items()} == dict.fromkeys(wrong, 1)
        assert "No consent" in results["acme/other", 7, ""]["message"]
        assert "was given for the GitLab merge request" in results[_REPO, 7, "github"]["message"]
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 1


class TestTheClearIsBuiltFromTheRecordedVerdict(TestCase):
    def setUp(self) -> None:
        self.ticket, self.maker = _delivery()
        self.coordinator = _task_of(TicketFactory(), "coordinator-1", "coordinating")

    def _clear(self, task: Task | None = None, sha: str = _SHA) -> Any:
        with _running_as(task or self.coordinator):
            return _call("ticket_clear", {"pr_id": 7, "slug": _REPO, "reviewed_sha": sha})

    def test_a_clear_without_a_recorded_verdict_is_refused_and_writes_no_row(self) -> None:
        with pytest.raises(ToolError, match="no merge-safe review by another reviewer is recorded"):
            self._clear()

        assert not MergeClear.objects.exists()

    def test_a_verdict_at_another_head_does_not_vouch_for_this_one(self) -> None:
        _verdict(sha="b" * 40)

        with pytest.raises(ToolError, match="no merge-safe review by another reviewer"):
            self._clear()

    def test_the_callers_own_verdict_is_not_a_review_by_another_reviewer(self) -> None:
        reviewer = _task_of(TicketFactory(), "cold-reviewer", "reviewing")
        _verdict(reviewer="cold-reviewer")

        with pytest.raises(ToolError, match="no merge-safe review by another reviewer"):
            self._clear(reviewer)

    def test_a_standing_hold_at_the_head_refuses_the_clear(self) -> None:
        _verdict()
        _verdict(verdict=ReviewVerdict.Verdict.HOLD, reviewer="other-reviewer")

        with pytest.raises(ToolError, match="CLEAR refused"):
            self._clear()

    def test_a_task_that_ran_the_work_cannot_clear_it_even_with_a_verdict(self) -> None:
        _verdict()

        with pytest.raises(ToolError, match="ran work on acme/widgets#7"):
            self._clear(self.maker)

    def test_a_substrate_change_is_left_to_the_cli(self) -> None:
        _verdict(blast_class=MergeClear.BlastClass.SUBSTRATE)

        with pytest.raises(ToolError, match="substrate change"):
            self._clear()

    def test_the_clear_is_issued_with_the_fields_of_the_recorded_verdict(self) -> None:
        _verdict(ticket=self.ticket)

        with patch("teatree.mcp.review_write_tools.run_command", return_value={"clear_id": 1}) as run:
            result = self._clear()

        assert result == {"clear_id": 1}
        assert run.call_args.args == ("ticket", "clear", 7, _REPO)
        assert run.call_args.kwargs == {
            "reviewed_sha": _SHA,
            "forge": "",
            "reviewer_identity": "cold-reviewer",
            "blast_class": "logic",
            "gh_verify_result": "green",
            "ticket_id": self.ticket.pk,
        }

    def test_no_tool_takes_a_reviewer_a_blast_class_or_an_authorization_from_the_call(self) -> None:
        tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
        exposed = set(tools["ticket_clear"].input_schema["properties"])
        exposed |= set(tools["review_approve"].input_schema["properties"])

        assert exposed == {"pr_id", "slug", "reviewed_sha", "forge", "repo", "mr"}
        assert not exposed & {"reviewer_identity", "blast_class", "human_authorize", "expedite_authorize"}


def _imports_of(module: ModuleType) -> set[str]:
    assert module.__file__ is not None
    source = Path(module.__file__).read_text(encoding="utf-8")
    return {
        alias.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom) for alias in node.names
    }


def test_the_tool_module_and_the_merge_gate_take_who_may_attest_from_the_one_attestation_module() -> None:
    identity_rules = {"is_non_reviewer_role", "is_independent_reviewer_identity", "normalize_reviewer_identity"}

    assert "approval_refusal" in _imports_of(operator_target)
    assert "clear_basis" in _imports_of(review_write_tools)
    assert "reviewer_independence_refusal" in _imports_of(authorization) | _imports_of(attestation)
    assert not (_imports_of(review_write_tools) | _imports_of(authorization)) & identity_rules


@pytest.mark.parametrize(
    ("finding", "anchor"),
    [
        ({"note": "n", "file": "app/x.py", "line": 12}, ("app/x.py", 12)),
        ({"note": "n", "anchor": "app/y.py:3", "file": "app/x.py", "line": 12}, ("app/y.py", 3)),
        ({"note": "n", "file": "app/x.py"}, None),
    ],
)
def test_a_finding_given_as_file_and_line_stays_inline(finding: dict[str, Any], anchor: tuple[str, int] | None) -> None:
    built = review_write_tools._seam_note(finding)

    assert not isinstance(built, str)
    assert built.anchor == anchor
