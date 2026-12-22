"""The MCP access row calls two tools through the real server: a colleague reads the issue and is refused the admin tool."""

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from teatree.backends.types import Service
from teatree.core.models import PullRequest, Ticket
from teatree.deployment_mode import MODE_SETTING
from teatree.mcp.access import TOOL_ACCESS, ToolAccess, ToolClass
from teatree.mcp.service_resolver import FORGE_CLIENTS, ServiceClient
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED
from teatree.smoke.worker_probes import RunContext
from tests._factory_label_forge_kit import FACTORY

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

_PRODUCT = "example-group/example-product"
_HELD = (
    "colleague: gitlab_issue allowed, review_request_check refused; "
    "admin: gitlab_issue allowed, review_request_check allowed"
)


@pytest.fixture
def forge() -> Iterator[list[str]]:
    read: list[str] = []

    def get_issue(url: str) -> dict[str, str]:
        read.append(url)
        return {"web_url": url}

    host = SimpleNamespace(get_issue=get_issue)
    with (
        patch.dict(FORGE_CLIENTS, {Service.GITLAB: ServiceClient(Service.GITLAB, lambda _name: host, "gitlab")}),
        patch("teatree.mcp.write_tools.run_command", return_value={"posted": False}),
    ):
        yield read


def _context(project: str = _PRODUCT, *, merge_request: bool = True) -> RunContext:
    ticket = Ticket.objects.create(
        overlay=FACTORY_OVERLAY,
        role=Ticket.Role.AUTHOR,
        issue_url=f"https://gitlab.com/{project}/-/work_items/902",
    )
    if merge_request:
        PullRequest.objects.create(
            ticket=ticket,
            overlay=FACTORY_OVERLAY,
            url=f"https://gitlab.com/{project}/-/merge_requests/78",
            repo=project,
            iid="78",
            state=PullRequest.State.MERGED,
        )
    return RunContext(ticket, {})


class TestMcpAccessProbe:
    def test_a_colleague_reads_the_issue_and_is_refused_the_admin_tool_and_an_admin_gets_both(
        self, forge: list[str]
    ) -> None:
        result = WORKER_CHECKS["mcp-access"](_context())

        assert (result.result, result.evidence) == (WORKED, _HELD)
        assert forge == [f"https://gitlab.com/{_PRODUCT}/-/issues/902"] * 2

    def test_the_factorys_own_issue_is_read_by_the_admin_alone(self, forge: list[str]) -> None:
        result = WORKER_CHECKS["mcp-access"](_context(FACTORY))

        assert (result.result, result.evidence) == (
            WORKED,
            "colleague: gitlab_issue refused, review_request_check refused; "
            "admin: gitlab_issue allowed, review_request_check allowed",
        )
        assert forge == [f"https://gitlab.com/{FACTORY}/-/issues/902"]

    def test_an_issue_of_a_repository_nobody_declared_fails_the_row(self, forge: list[str]) -> None:
        result = WORKER_CHECKS["mcp-access"](_context("example-group/undeclared"))

        assert result.result == FAILED
        assert "admin: gitlab_issue refused" in result.evidence
        assert forge == []

    @pytest.mark.parametrize(
        ("registry", "result", "finding"),
        [
            ("invited", WORKED, "stdio owner: registered"),
            ("not invited", BLOCKED, "stdio owner: not registered"),
            ("no admin", BLOCKED, "stdio owner: not registered"),
        ],
    )
    def test_in_personal_mode_the_row_works_only_when_the_owner_is_a_registered_person(
        self, monkeypatch: pytest.MonkeyPatch, forge: list[str], registry: str, result: str, finding: str
    ) -> None:
        Operator.objects.all().delete()
        if registry != "no admin":
            user = get_user_model().objects.create_superuser(username="owner", email="", password=None)
            Operator.objects.create(gitlab_handle="the-owner", role="admin", slack_id="U0OWNER", user=user)
        if registry == "invited":
            invite("the-owner")
        monkeypatch.setenv(MODE_SETTING, "personal")

        row = WORKER_CHECKS["mcp-access"](_context())

        assert (row.result, row.evidence) == (result, f"{_HELD}; {finding}")

    def test_an_admin_tool_a_colleague_reaches_fails_the_row(self, forge: list[str]) -> None:
        with patch.dict(TOOL_ACCESS, {"review_request_check": ToolAccess(ToolClass.READ_ANY)}):
            result = WORKER_CHECKS["mcp-access"](_context())

        assert result.result == FAILED
        assert "colleague: gitlab_issue allowed, review_request_check allowed" in result.evidence

    def test_an_issue_read_that_stops_after_the_access_check_is_blocked_never_worked(self, forge: list[str]) -> None:
        def unreadable(url: str) -> dict[str, str]:
            raise ConnectionError(url)

        with patch.dict(
            FORGE_CLIENTS,
            {
                Service.GITLAB: ServiceClient(
                    Service.GITLAB, lambda _name: SimpleNamespace(get_issue=unreadable), "gitlab"
                )
            },
        ):
            result = WORKER_CHECKS["mcp-access"](_context())

        assert result.result == BLOCKED
        assert "colleague: gitlab_issue stopped (" in result.evidence
        assert "review_request_check refused" in result.evidence

    def test_a_run_with_no_merge_request_is_blocked(self, forge: list[str]) -> None:
        result = WORKER_CHECKS["mcp-access"](_context(merge_request=False))

        assert result.result == BLOCKED
        assert forge == []
