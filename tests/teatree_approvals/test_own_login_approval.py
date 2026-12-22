# test-path: cross-cutting — drives the writer-less approval through the real GitLab client and the write guard.
"""A personal instance with no forge writer approves a colleague's merge request as its owner, and only that one."""

import os
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.approvals.own_login_approval import OwnLoginApproval
from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.backends.gitlab.merge_request_approval import lagging_approval
from teatree.config.discovery import BUILT_IN_OVERLAY
from teatree.core.merge.bound_token import GatedWrite, gated_owner_approval
from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.deployment_mode import MODE_SETTING, PERSONAL_ACTIONS, SWITCHES
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.forge_writer.rules.rest import OWNER_KINDS
from teatree.forge_writer.venue import writes_with_its_own_login
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite
from teatree.personal_actions import RiskyAction
from teatree.seam_default.connectors_facet import ForgeWritesHook
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import COLLEAGUE, MR_IID, PATH, FakeGitLab, FakeSlackLog

OWNER = "the-owner"
HEAD = "b" * 40
OTHER_HEAD = "c" * 40
BASE_URL = "https://gitlab.com/api/v4"
URL = f"https://gitlab.com/{PATH}/-/merge_requests/{MR_IID}"
APPROVE = f"projects/{PATH.replace('/', '%2F')}/merge_requests/{MR_IID}/approve"


class _ApprovingGitLab(FakeGitLab):
    """GitLab as the owner's login meets it: an approval it accepts shows on the merge request afterwards."""

    def __init__(self) -> None:
        super().__init__(author=COLLEAGUE, login=OWNER)
        self.approvers: list[str] = []
        self.keeps_approvals = True
        self.state = "opened"
        self.approvals_readable = True

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> Any:
        if route.endswith("/approve") and method == "POST":
            self.approvers += [self.login] if self.keeps_approvals else []
            return {"approved_by": [{"user": {"username": name}} for name in self.approvers]}
        if route.endswith("/approvals"):
            return (
                {"approved_by": [{"user": {"username": name}} for name in self.approvers]}
                if self.approvals_readable
                else []
            )
        if route.endswith(f"/merge_requests/{MR_IID}") and method == "GET":
            return {**super()._answer(method, route, payload), "state": self.state, "draft": False}
        return super()._answer(method, route, payload)

    def approvals_sent(self) -> list[dict[str, object]]:
        return [self.payload(request) for request in self.writes if request.url.path.endswith("/approve")]


class _PersonalInstanceWithoutWriter(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        self.enterContext(declaring([entry("proj", PATH)]))
        for name in SWITCHES:
            os.environ.pop(name, None)
        self.gitlab = self.enterContext(_ApprovingGitLab())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(patch("teatree.backends.gitlab.http_client.forge_write_hook", return_value=ForgeWritesHook()))
        client = GitLabHTTPClient(token="owner-fixture", base_url=BASE_URL)
        self.merge_request = GitLabMergeRequest(url=URL, project=PATH, iid=MR_IID, client=client)

    def approve(self) -> str:
        return OwnLoginApproval(self.merge_request, OWNER).approve_colleague(PrRef(PATH, MR_IID, "gitlab"), HEAD)


class TestTheReviewedApprovalGoesOutWithTheOwnersLogin(_PersonalInstanceWithoutWriter):
    def test_personal_mode_without_a_writer_approves_with_its_own_login(self) -> None:
        assert writes_with_its_own_login()
        assert RiskyAction.COLLEAGUE_APPROVE in PERSONAL_ACTIONS.split(",")

    def test_the_approval_lands_once_at_the_reviewed_head(self) -> None:
        assert self.approve() == ""

        assert self.gitlab.approvals_sent() == [{"sha": HEAD}]
        assert ForgeWrite.objects.filter(kind="approve", status=ForgeWrite.Status.LANDED).count() == 1

    def test_a_login_that_is_not_the_owner_writes_nothing(self) -> None:
        self.gitlab.login = "someone-else"

        assert "is not the owner" in self.approve()
        assert self.gitlab.writes == []

    def test_the_owners_own_merge_request_is_not_approved(self) -> None:
        self.gitlab.author = OWNER

        assert "is the author" in self.approve()
        assert self.gitlab.writes == []

    def test_an_approval_gitlab_accepted_is_landed_though_it_does_not_show_yet(self) -> None:
        self.gitlab.keeps_approvals = False

        with self.assertLogs("teatree.approvals.own_login_approval", "WARNING") as logged:
            assert self.approve() == ""

        assert self.gitlab.approvals_sent() == [{"sha": HEAD}]
        assert lagging_approval() in logged.output[0]

    def test_an_approval_whose_read_back_fails_is_landed(self) -> None:
        self.gitlab.approvals_readable = False

        with self.assertLogs("teatree.approvals.own_login_approval", "WARNING") as logged:
            assert self.approve() == ""

        assert self.gitlab.approvals_sent() == [{"sha": HEAD}]
        assert lagging_approval(MergeRequestUnreadableError) in logged.output[0]

    def test_an_approval_answered_with_a_redirect_did_not_land(self) -> None:
        self.gitlab.write_status = 302

        assert self.approve() == "GitLab answered HTTP 302 to the approval"

    def test_a_merge_request_merged_before_the_write_is_not_approved_and_sends_nothing(self) -> None:
        self.gitlab.state = "merged"

        assert "not open" in self.approve()
        assert self.gitlab.approvals_sent() == []


class TestOnlyTheGatedApprovalPassesTheWriteGuard(_PersonalInstanceWithoutWriter):
    def test_an_approval_at_another_head_is_refused_and_sends_nothing(self) -> None:
        with (
            gated_owner_approval(PATH, MR_IID, HEAD),
            pytest.raises(ForgeWriteRefusedError, match="approve is refused"),
        ):
            self.merge_request.client.post_status(APPROVE, {"sha": OTHER_HEAD})

        assert self.gitlab.writes == []

    def test_an_approval_of_another_merge_request_is_refused_and_sends_nothing(self) -> None:
        other = APPROVE.replace(f"/merge_requests/{MR_IID}/", f"/merge_requests/{MR_IID + 1}/")
        with (
            gated_owner_approval(PATH, MR_IID, HEAD),
            pytest.raises(ForgeWriteRefusedError, match="approve is refused"),
        ):
            self.merge_request.client.post_status(other, {"sha": HEAD})

        assert self.gitlab.writes == []

    def test_an_approval_outside_the_review_gate_is_refused(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match="approve is refused"):
            self.merge_request.client.post_status(APPROVE, {"sha": HEAD})

        assert self.gitlab.writes == []

    def test_an_approval_of_another_project_is_refused_and_sends_nothing(self) -> None:
        other = APPROVE.replace(PATH.replace("/", "%2F"), "group%2Fother")
        with (
            gated_owner_approval(PATH, MR_IID, HEAD),
            pytest.raises(ForgeWriteRefusedError, match="approve is refused"),
        ):
            self.merge_request.client.post_status(other, {"sha": HEAD})

        assert self.gitlab.writes == []

    def test_a_scope_with_no_project_or_no_head_admits_nothing(self) -> None:
        for project, head in (("", HEAD), (PATH, "")):
            with (
                self.subTest(project=project, head=head),
                gated_owner_approval(project, MR_IID, head),
                pytest.raises(ForgeWriteRefusedError, match="approve is refused"),
            ):
                self.merge_request.client.post_status(APPROVE, {"sha": head})

        assert self.gitlab.writes == []

    def test_the_guard_is_the_one_the_built_in_overlay_registers(self) -> None:
        registry = {BUILT_IN_OVERLAY.name: BUILT_IN_OVERLAY.load()()}
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=registry):
            assert type(forge_write_hook(required=True)) is ForgeWritesHook


def test_every_gated_write_is_an_owner_kind_the_rest_rules_refuse_by_default() -> None:
    assert {kind.value for kind in GatedWrite} <= OWNER_KINDS
