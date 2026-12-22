"""A new forge issue opens for a person who asked for it, and otherwise only where the one setting is on."""

import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.issue_ops import NewIssuesRefusedError
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.issue_writes.issue_origin import (
    AUTOMATIC_ISSUES_SETTING,
    asked_by_a_person,
    asked_by_the_caller,
    may_open_an_issue,
)
from teatree.core.management.commands._create_sub import SubItem, create_sub_item
from teatree.core.operator_auth.owner_launch import AUTOMATION_ENV_NAMES
from teatree.deploy_roles import ROLE_SETTING
from teatree.deployment_mode import MODE_SETTING, OFF, ON
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.mcp.access import LOCAL_ADMIN, Caller
from teatree.ops.models import ForgeWrite
from teatree.smoke.smoke_ticket import file_issue
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV
from teatree.utils.env import RUN_TASK_ENV
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import PATH, FakeGitLab, FakeSlackLog
from tests._overlay_hooks import stub_overlay
from tests._start_gate import ADMIN_SHELL, ROOT, Hop, at_a_terminal
from tests.factories import TaskFactory

PERSONAL = {MODE_SETTING: "personal"}
ASKED = "an example request"
#: Each case: the deployment's environment, the request a person made (blank for none), and whether the issue opens.
CASES: dict[str, tuple[dict[str, str], str, bool]] = {
    "company, unset": ({}, "", False),
    "company, blank": ({AUTOMATIC_ISSUES_SETTING: " "}, "", False),
    "company, unset, asked": ({}, ASKED, True),
    "company, on": ({AUTOMATIC_ISSUES_SETTING: ON}, "", True),
    "company, off": ({AUTOMATIC_ISSUES_SETTING: OFF}, "", False),
    "company, off, asked": ({AUTOMATIC_ISSUES_SETTING: OFF}, ASKED, True),
    "company, unreadable value": ({AUTOMATIC_ISSUES_SETTING: "maybe"}, "", False),
    "personal, unset": (PERSONAL, "", False),
    "personal, blank request": (PERSONAL, "  ", False),
    "personal, asked": (PERSONAL, ASKED, True),
    "personal, on": ({**PERSONAL, AUTOMATIC_ISSUES_SETTING: " on "}, "", True),
    "personal, wrong case": ({**PERSONAL, AUTOMATIC_ISSUES_SETTING: "ON"}, "", False),
}


@contextmanager
def deployed(env: Mapping[str, str]) -> Iterator[None]:
    with patch.dict(os.environ, env):
        for name in {MODE_SETTING, AUTOMATIC_ISSUES_SETTING} - env.keys():
            os.environ.pop(name, None)
        yield


# The shipped overlay is the one that registers the forge-write guard every creation passes.
@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestANewIssue(TestCase):
    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(declaring([entry("proj", PATH)]))

    def test_opens_for_a_person_who_asked_and_otherwise_only_where_the_setting_is_on(self) -> None:
        host = GitLabCodeHost(client=GitLabAPI(token="bot-fixture"))
        for label, (env, request, opens) in CASES.items():
            with self.subTest(label), deployed(env), asked_by_a_person(request):
                assert may_open_an_issue() is opens
                if opens:
                    host.create_issue(repo=PATH, title=label, body="b")
                    continue
                with pytest.raises(ForgeWriteRefusedError, match=AUTOMATIC_ISSUES_SETTING):
                    host.create_issue(repo=PATH, title=label, body="b")

        opened = sum(opens for _env, _request, opens in CASES.values())
        assert [request.method for request in self.gitlab.writes] == ["POST"] * opened
        refused = ForgeWrite.objects.filter(status=ForgeWrite.Status.REFUSED, kind="issue_create")
        assert refused.count() == len(CASES) - opened

    def test_the_mark_ends_with_its_block(self) -> None:
        with deployed(PERSONAL):
            with asked_by_a_person(ASKED):
                inside = may_open_an_issue()
            assert (inside, may_open_an_issue()) == (True, False)


ADMIN = "an-admin"


class TestACommandAsksOnlyForTheOperatorTheStartApprovalRecognises(TestCase):
    def setUp(self) -> None:
        self.enterContext(deployed(PERSONAL))
        registry = {"an-overlay": stub_overlay(is_admin_login=lambda login: login == ADMIN)}
        self.enterContext(patch("teatree.core.intake.interactive_operator.get_all_overlays", return_value=registry))

    @staticmethod
    def asks(
        *,
        login: str = ADMIN,
        env: Mapping[str, str] | None = None,
        terminal: bool = True,
        chain: tuple[Hop, ...] = ADMIN_SHELL,
    ) -> bool:
        with at_a_terminal(login, chain=chain):
            os.environ.pop(ROLE_SETTING, None)
            os.environ.update(env or {})
            with patch.object(sys.stdin, "isatty", return_value=terminal), asked_by_the_caller():
                return may_open_an_issue()

    def test_an_admin_at_a_terminal_outside_every_role_and_run_asks(self) -> None:
        assert self.asks() is True

    def test_a_missing_terminal_or_a_login_that_is_no_admin_follows_the_switch(self) -> None:
        assert (self.asks(terminal=False), self.asks(login="a-colleague")) == (False, False)

    def test_a_run_task_id_follows_the_switch_whichever_task_it_names(self) -> None:
        admin_asked = TaskFactory.create(slack_origin={"asker_level": "admin"})
        assert self.asks(env={RUN_TASK_ENV: str(admin_asked.pk)}) is False

    def test_a_run_above_or_an_unreadable_hop_follows_the_switch(self) -> None:
        above = (Hop(), Hop(environ=None, uid=ROOT), Hop(environ=f"{RUN_TASK_ENV}=12\0".encode()))
        assert (self.asks(chain=above), self.asks(chain=(Hop(), Hop(status=False)))) == (False, False)

    def test_a_process_that_names_an_admin_asked_task_under_another_run_changes_nothing(self) -> None:
        admin_asked = TaskFactory.create(slack_origin={"asker_level": "admin"})
        chain = (
            Hop(environ=f"{RUN_TASK_ENV}={admin_asked.pk}\0".encode()),
            Hop(environ=f"{RUN_TASK_ENV}=12\0".encode()),
        )
        assert self.asks(chain=chain) is False

    def test_a_deployed_role_never_asks_from_a_terminal(self) -> None:
        assert self.asks(env={ROLE_SETTING: "worker"}) is False

    def test_an_automatic_creator_at_an_admins_terminal_stays_automatic(self) -> None:
        host = MagicMock()
        with at_a_terminal(ADMIN):
            assert file_issue(host, "a fix nobody asked for", "b", []) == ""
        host.create_issue.assert_not_called()


OWNER_OVER_STDIO = replace(LOCAL_ADMIN, key="gitlab:the-owner")
PRODUCT = "example-group/example-product"
CLOSED = "example-group/tooling/example-factory"


@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestAPersonalInstanceFilesForTheOwnerOutsideItsClosedProjects(TestCase):
    """Automatic issues off, inside a deployed role: the owner's own MCP filing opens, a closed project takes none."""

    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(deployed({**PERSONAL, ROLE_SETTING: "admin"}))
        closed = entry("example-factory", CLOSED, closed=True, closed_exempt_issues=[7])
        self.enterContext(declaring([entry("example-product", PRODUCT), entry("proj", PATH), closed]))
        self.host = GitLabCodeHost(client=GitLabAPI(token="bot-fixture"))

    def file(self, caller: Caller, repo: str) -> object:
        with asked_by_a_person(caller.request()):
            return self.host.create_issue(repo=repo, title="a finding", body="b")

    def test_the_owner_his_launcher_names_files_in_a_product_repository(self) -> None:
        self.file(OWNER_OVER_STDIO, PRODUCT)

        assert [request.method for request in self.gitlab.writes] == ["POST"]

    def test_a_closed_project_opens_no_new_issue_even_for_the_owner(self) -> None:
        with pytest.raises(NewIssuesRefusedError, match="no new issue in example-factory"):
            self.file(OWNER_OVER_STDIO, CLOSED)

        assert self.gitlab.writes == []

    def test_no_issue_opens_while_the_declared_repositories_cannot_be_read(self) -> None:
        with declaring(readable=False), pytest.raises(BackendResolutionError, match="could not be read"):
            self.file(OWNER_OVER_STDIO, PRODUCT)

        assert self.gitlab.writes == []

    def test_a_local_caller_no_launcher_named_follows_the_switch(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=AUTOMATIC_ISSUES_SETTING):
            self.file(LOCAL_ADMIN, PRODUCT)


@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestACommandTheOwnerExecsIntoADeployedRoleIsHisRequest(TestCase):
    """Automatic issues off, inside the admin workload: a command the owner's own exec starts files as their request."""

    def setUp(self) -> None:
        self.gitlab = self.enterContext(FakeGitLab())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(deployed({**PERSONAL, ROLE_SETTING: "admin"}))
        self.enterContext(declaring([entry("example-product", PRODUCT), entry("proj", PATH)]))
        for name in AUTOMATION_ENV_NAMES:
            os.environ.pop(name, None)
        self.owner = "gitlab:the-owner"
        workload = stub_overlay(mcp_stdio_person=lambda: self.owner)
        overlays = {"an-overlay": workload}
        self.enterContext(patch("teatree.core.operator_auth.owner_launch.get_all_overlays", return_value=overlays))
        self.host = GitLabCodeHost(client=GitLabAPI(token="bot-fixture"))

    def file(self, *, parent: int = 0, env: Mapping[str, str] | None = None) -> None:
        with patch.object(os, "getppid", return_value=parent), patch.dict(os.environ, env or {}), asked_by_the_caller():
            self.host.create_issue(repo=PRODUCT, title="a finding", body="b")

    def test_the_owners_own_exec_files_in_a_product_repository(self) -> None:
        self.file()

        assert [request.method for request in self.gitlab.writes] == ["POST"]

    def test_a_command_started_inside_the_pod_follows_the_switch(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=AUTOMATIC_ISSUES_SETTING):
            self.file(parent=4321)

    def test_a_command_carrying_an_automation_name_follows_the_switch(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=AUTOMATIC_ISSUES_SETTING):
            self.file(env={DISPATCHED_AGENT_ENV: "1"})

    def test_a_workload_that_names_no_owner_follows_the_switch(self) -> None:
        self.owner = ""
        with pytest.raises(ForgeWriteRefusedError, match=AUTOMATIC_ISSUES_SETTING):
            self.file()

    def test_create_sub_opens_the_child_as_the_owners_request(self) -> None:
        opened: list[bool] = []

        def create_sub_issue(**_fields: object) -> dict[str, object]:
            opened.append(may_open_an_issue())
            return {"iid": 3, "web_url": f"https://gitlab.com/{PRODUCT}/-/issues/3"}

        host = MagicMock(create_sub_issue=create_sub_issue)
        parent = f"https://gitlab.com/{PRODUCT}/-/issues/1"
        with (
            patch.object(os, "getppid", return_value=0),
            patch("teatree.backends.loader.get_code_host_for_url", return_value=host),
        ):
            result = create_sub_item(SubItem(parent, "a child", "b", [], "issue"), write=lambda _line: None)

        assert (opened, result.get("child_iid")) == ([True], 3)
