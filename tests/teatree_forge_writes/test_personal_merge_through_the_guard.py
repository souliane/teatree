# test-path: cross-cutting — drives the personal merge from the sweep through the merge chokepoint and the write guard.
"""A personal instance with no forge writer sends its gated merge itself, and the write guard lets only that one out."""

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import httpx
import pytest

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.backends.gitlab.merge_rpc import GitLabApiMergeRpc
from teatree.core.backend_protocols import PrMergeState, PrMessage
from teatree.core.models import ConfigSetting
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.loop.scanners.unaudited_merge import factory_merged
from teatree.merge_gates.renovate_fix import open_bot_requests
from teatree.ops.models import ForgeWrite
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from tests._fake_gitlab_merge_request import HEAD
from tests._forge_write_kit import FakeGitLab, FakeSlackLog
from tests.teatree_forge_writes.test_personal_merge_rule import INTEGRATIONS, OWNER, PR_ID, PRODUCT, _PersonalInstance

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

BASE_URL = "https://gitlab.com/api/v4"
TITLE = "feat: a change"
MESSAGE = PrMessage(title=TITLE, body="")
APPROVE = f"projects/{INTEGRATIONS.replace('/', '%2F')}/merge_requests/{PR_ID}/approve"


class _MergingGitLab(FakeGitLab):
    """Answers the merge request, its project and the merge and train writes the way GitLab does."""

    def __init__(self) -> None:
        super().__init__(author="the-owner", login="the-owner")
        self.train_projects: set[str] = set()
        self.merge_answer_lost = False

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> Any:
        if method == "GET" and route.startswith("projects/") and "/" not in route.removeprefix("projects/"):
            project = route.removeprefix("projects/").replace("%2F", "/")
            return {"id": 42, "path_with_namespace": project, "merge_trains_enabled": project in self.train_projects}
        if method == "PUT" and route.endswith("/merge"):
            return {"iid": PR_ID, "state": "merged", "merge_commit_sha": "c" * 40}
        if method == "POST" and "/merge_trains/merge_requests/" in route:
            return [{"id": 1, "merge_request": {"iid": PR_ID}, "status": "idle"}]
        return super()._answer(method, route, payload)

    def _transport(self, request: httpx.Request) -> httpx.Response:
        response = super()._transport(request)
        if self.merge_answer_lost and request.method == "PUT" and request.url.path.endswith(f"/{PR_ID}/merge"):
            lost = "the merge was taken and its answer lost"
            raise httpx.ReadTimeout(lost, request=request)
        if request.method == "POST" and "/merge_trains/" in request.url.raw_path.decode():
            return httpx.Response(httpx.codes.CREATED, content=response.content, request=request)
        return response

    def _item(self, kind: str, iid: int) -> dict[str, object]:
        return super()._item(kind, iid) | {"sha": HEAD, "title": TITLE, "description": "", "squash": False}

    def sent(self, method: str, tail: str) -> list[dict[str, object]]:
        return [
            self.payload(request)
            for request in self.writes
            if request.method == method and request.url.raw_path.decode().split("?", 1)[0].endswith(tail)
        ]


class _ThroughTheGuard(_PersonalInstance):
    """The real GitLab code host, client, hook and guard: only the HTTP transport is answered here."""

    def setUp(self) -> None:
        super().setUp()
        self.gitlab = self.enterContext(_MergingGitLab())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.backend = GitLabCodeHost(client=GitLabAPI(token="owner-fixture", base_url=BASE_URL))
        self.query = cast(
            "CodeHostQuery",
            SimpleNamespace(
                **{**vars(self.query), "backend": self.backend, "pr_message": lambda: MESSAGE, "pr_web_url": str}
            ),
        )


class TestAPersonalInstanceSendsTheGatedMergeThroughTheWriteGuard(_ThroughTheGuard):
    def test_an_approved_change_merges_at_its_head_with_the_instances_own_login(self) -> None:
        result = self.sweep()

        assert (result.merged, result.refusal) == (True, "")
        [merge] = self.gitlab.sent("PUT", f"/merge_requests/{PR_ID}/merge")
        assert merge["sha"] == HEAD
        assert ForgeWrite.objects.filter(kind="merge", status=ForgeWrite.Status.LANDED).count() == 1

    def test_a_merge_the_forge_took_whose_answer_was_lost_is_the_factorys_merge(self) -> None:
        """Mutant: record a write whose answer was lost as failed and a merge made as the owner raises no alert."""
        self.gitlab.merge_answer_lost = True
        landed = PrMergeState(state="MERGED", merge_commit_oid="c" * 40, merged_by=OWNER, merged_at="2026-12-10T12:00Z")
        self.query = cast("CodeHostQuery", SimpleNamespace(**{**vars(self.query), "pr_merge_state": lambda: landed}))

        result = self.sweep()

        assert result.merged
        assert len(self.gitlab.sent("PUT", f"/merge_requests/{PR_ID}/merge")) == 1
        assert factory_merged(INTEGRATIONS, PR_ID)

    def test_a_change_in_a_merge_train_project_joins_its_train_at_its_head(self) -> None:
        self.target(PRODUCT)
        self.gitlab.train_projects.add(PRODUCT)

        result = self.sweep()

        assert (result.merged, result.waiting) == (False, True)
        assert f"merge train join at {HEAD[:8]} is not recorded" in result.refusal
        [join] = self.gitlab.sent("POST", f"/merge_trains/merge_requests/{PR_ID}")
        assert (join["sha"], join["auto_merge"]) == (HEAD, True)
        assert self.gitlab.sent("PUT", f"/merge_requests/{PR_ID}/merge") == []

    def test_a_change_no_colleague_approved_sends_nothing(self) -> None:
        self.merge_request.approvers = []

        result = self.sweep()

        assert (result.merged, result.waiting) == (False, True)
        assert self.gitlab.writes == []

    def test_an_instance_that_does_not_merge_as_its_owner_still_leaves_every_merge_to_the_writer(self) -> None:
        self.target("example-group/tooling/example-factory")
        with (
            patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "own_mr_merge,solo_merge"}),
            pytest.raises(ForgeWriteRefusedError, match="merge is refused"),
        ):
            self.sweep()

        assert self.gitlab.writes == []

    def test_a_merge_sent_around_the_merge_gates_is_refused_and_sends_nothing(self) -> None:
        rpc = GitLabApiMergeRpc(self.backend.client)

        with pytest.raises(ForgeWriteRefusedError, match="merge is refused"):
            rpc.merge_pr_squash_bound(slug=INTEGRATIONS, pr_id=PR_ID, expected_head_oid=HEAD, message=MESSAGE)

        assert self.gitlab.writes == []

    def test_an_approval_stays_refused(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match="approve is refused"):
            self.backend.client.post_status(APPROVE)

        assert self.gitlab.writes == []


class TestAPersonalInstanceMergesARenovateRequestAColleagueApproved(_ThroughTheGuard):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        self.target(PRODUCT)
        self.merge_request.author, self.merge_request.bot = "group_1_bot_abc", True
        self.merge_request.source_branch = "renovate/base-images"

    def test_it_merges_at_its_head_through_the_guard(self) -> None:
        result = self.sweep()

        assert (result.merged, result.refusal) == (True, "")
        [merge] = self.gitlab.sent("PUT", f"/merge_requests/{PR_ID}/merge")
        assert merge["sha"] == HEAD

    def test_another_bots_approved_request_merges_too(self) -> None:
        self.merge_request.author, self.merge_request.source_branch = "a-dependency-bot", "deps/bump-lib"

        assert self.sweep().merged

    def test_a_release_or_pin_request_sends_nothing(self) -> None:
        ConfigSetting.objects.set_value("pin_release_branch_prefixes", ["pin/", "release/"])
        for branch in ("release/1.4", "pin/api-1.47"):
            with self.subTest(branch=branch):
                self.merge_request.author, self.merge_request.source_branch = "a-release-bot", branch

                result = self.sweep()

                assert not result.merged
                assert self.gitlab.writes == []


class TestAPersonalInstanceListsEveryBotsOpenRequest(_ThroughTheGuard):
    def test_a_bots_request_is_listed_and_a_persons_is_not(self) -> None:
        host = MagicMock()
        bot = {"web_url": "https://gitlab.com/x/y/-/merge_requests/1", "author": {"username": "a-dependency-bot"}}
        person = {"web_url": "https://gitlab.com/x/y/-/merge_requests/2", "author": {"username": "a-colleague"}}
        host.list_prs.return_value = [bot, person]
        with patch("teatree.merge_gates.renovate_fix.owns_forge_item", return_value=True):
            assert open_bot_requests(host, ["x/y"], None) == [bot]
