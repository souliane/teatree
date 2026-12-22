"""Intake takes every issue assigned to the forge token's account, in any project; an undeclared project's is skipped."""

from unittest.mock import MagicMock

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.loop.scanners.issue_intake_discovery import IntakeDiscovery
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake import factory_presence
from tests._source_activity_kit import declare_factory_logins

pytestmark = pytest.mark.usefixtures("factory_scene")

_BOT = "factory-bot"
_DECLARED = "https://gitlab.com/example-group/tooling/billingapi/-/work_items/59"
_UNDECLARED = "https://gitlab.com/elsewhere/unknown/-/work_items/1"


def _issue(url: str) -> dict[str, object]:
    return {"web_url": url, "state": "opened", "assignees": [{"username": _BOT}], "labels": []}


class TestIntakeListsEveryIssueAssignedToTheTokensAccount(TestCase):
    def setUp(self) -> None:
        declare_factory_logins(self, {"gitlab.com": [_BOT]})

    def test_the_factory_scope_is_the_token_account_in_every_project(self) -> None:
        assert factory_presence.factory_assignee_scope() == ((_BOT,), None)

    def test_with_no_repository_scope_one_account_wide_query_is_asked_and_nothing_else(self) -> None:
        host = MagicMock(spec=CodeHostBackend)
        host.list_my_assigned_issues.return_value = [_issue(_DECLARED), _issue(_UNDECLARED)]

        found = IntakeDiscovery(host, (_BOT,), None, "issue_intake").candidates()

        assert [issue["web_url"] for issue in found] == [_DECLARED, _UNDECLARED]
        assert not host.list_assigned_issues.called
        assert not host.list_authored_issues.called
        assert not host.list_labeled_issues.called

    def test_an_issue_in_a_project_with_no_declared_repository_is_skipped_quietly(self) -> None:
        refusal = factory_presence.intake_refusal(_issue(_UNDECLARED), FACTORY_OVERLAY)

        assert refusal == "its project elsewhere/unknown has no declared repository, so it is skipped"
        assert not IntakeRefusalNotice.objects.exists()

    def test_an_issue_in_a_declared_project_is_not_skipped_for_its_project(self) -> None:
        assert factory_presence.undeclared_project(_issue(_DECLARED)) == ""

    def test_an_issue_whose_link_names_no_project_is_skipped_rather_than_read_as_declared(self) -> None:
        for link in ("", "https://gitlab.com/no-issue-here"):
            with self.subTest(link=link):
                refusal = factory_presence.intake_refusal({"web_url": link}, FACTORY_OVERLAY)
                assert refusal.endswith("has no declared repository, so it is skipped")
