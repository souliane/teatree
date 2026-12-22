"""A person's merge of a pull request whose base branch merges through a queue joins the queue at the head."""

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.core.forge_merge_result import forge_merge_result
from teatree.core.pr_message import TEXT_CHANGED_SINCE_SCAN, PrMessage
from teatree.forge_writer.github_owner import GitHubLiveMergeRequest
from teatree.forge_writer.owner_request import MergeOptions, OwnerRequest, Verb
from teatree.forge_writer.owner_verbs import _Act
from teatree.forge_writer.policy import Admitted
from teatree.forge_writer.transport import PinnedSender
from tests._github_api_fake import TOKEN, FakeGitHub
from tests.teatree_core.gates.test_merge_message_gate import _FOOTER

if TYPE_CHECKING:
    from teatree.forge_writer.user_fallback import UserGrant

REPO = "example-owner/example-repo"
NODE = "PR_kwDOexample12"
HEAD = "c" * 40
TITLE = "feat: a change"
ENTRY = {"id": "MQE_example12", "state": "QUEUED", "position": 1}
MERGE = f"PUT /repos/{REPO}/pulls/12/merge"


class _Tokens:
    def token_for(self, _project_ref: str) -> str:
        return TOKEN

    def path_for(self, project_ref: str) -> str:
        return project_ref

    def refresh_soon(self) -> None:
        pass


class TestTheWriterJoinsAQueuedBranchAsItJoinsATrain(TestCase):
    def setUp(self) -> None:
        self.queued = True
        self.entry: dict[str, object] | None = None
        self.removed: dict[str, object] | None = None
        self.joins: list[dict[str, object]] = []
        self.fake = FakeGitHub(graphql=self._graphql)
        self.fake.answer("PUT", f"/repos/{REPO}/pulls/12/merge", {"merged": True, "sha": HEAD})
        self.live_title = TITLE
        self.body = ""

    def _graphql(self, query: str, variables: dict[str, object]) -> object:
        if "enqueuePullRequest" in query:
            self.joins.append(variables)
            return {"data": {"enqueuePullRequest": {"mergeQueueEntry": ENTRY}}}
        pull = {
            "id": NODE,
            "headRefOid": HEAD,
            "isMergeQueueEnabled": self.queued,
            "mergeQueueEntry": self.entry,
            "timelineItems": {"nodes": [self.removed] if self.removed else []},
        }
        return {"data": {"repository": {"pullRequest": pull}}}

    def _sent(self, method: str, url: str, **sent: object) -> httpx.Response:
        content = json.dumps(sent["json"]).encode()
        return self.fake._handle(
            httpx.Request(method, url, headers=cast("dict[str, str]", sent["headers"]), content=content)
        )

    def merge(self) -> httpx.Response:
        scanned = PrMessage(title=TITLE, body=self.body).as_text()
        request = OwnerRequest(
            Verb.MERGE, REPO, 12, HEAD, "example-person", forge="github", merge=MergeOptions(scanned, TITLE)
        )
        live = GitHubLiveMergeRequest(
            detail={"state": "opened", "sha": HEAD, "title": self.live_title, "description": self.body},
            pipelines=[],
            discussions=[],
            approvals={},
        )
        grant = cast("UserGrant", SimpleNamespace(token=TOKEN, handle="example-person"))
        admitted = Admitted(kind="merge", project_ref=REPO, item="pulls/12", lane="owner")
        act = _Act(PinnedSender("https://api.github.com", _Tokens(), "github"), admitted, request, grant, live, "")
        with self.fake.serving(), patch("teatree.forge_writer.transport.pooled_http.request", self._sent):
            return act({"sha": HEAD})

    def test_a_queued_branch_is_joined_at_the_head_and_read_back_as_a_joined_train(self) -> None:
        response = self.merge()

        assert self.joins == [{"pullRequestId": NODE, "expectedHeadOid": HEAD}]
        assert MERGE not in self.fake.targets
        assert forge_merge_result(response).joined_merge_train

    def test_a_branch_without_a_queue_merges_directly(self) -> None:
        self.queued = False

        response = self.merge()

        assert (self.joins, MERGE in self.fake.targets) == ([], True)
        assert not forge_merge_result(response).joined_merge_train

    def test_an_entry_already_on_the_queue_is_not_enqueued_again(self) -> None:
        self.entry = dict(ENTRY)

        response = self.merge()

        assert (self.joins, MERGE in self.fake.targets) == ([], False)
        assert forge_merge_result(response).joined_merge_train

    def test_a_text_edited_after_the_scan_or_a_head_the_queue_removed_is_refused_unsent(self) -> None:
        self.live_title = "feat: edited after the scan"
        edited = self.merge()
        self.live_title, self.removed = TITLE, {"reason": "FAILED_CHECKS", "beforeCommit": {"oid": HEAD}}
        removed = self.merge()

        assert (edited.status_code, removed.status_code) == (412, 412)
        assert TEXT_CHANGED_SINCE_SCAN in edited.text
        assert "left the merge queue at this head" in removed.text
        assert (self.joins, MERGE in self.fake.targets) == ([], False)

    def test_a_text_the_merge_message_scan_refuses_is_refused_as_the_train_join_refuses_it(self) -> None:
        self.body = _FOOTER

        response = self.merge()

        assert response.status_code == 412
        assert (self.joins, MERGE in self.fake.targets) == ([], False)
