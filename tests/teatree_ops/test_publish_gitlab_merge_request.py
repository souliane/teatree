from typing import Any

import pytest
from django.test import TestCase

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.backend_protocols import PrTextWriter
from teatree.core.publishing.host import CodeHostPublishHost, build_publish_host
from teatree.core.publishing.publish import PublishKind, PublishRefusedError
from teatree.ops.models import ForgeWrite
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import ITEM_ROUTE, MR_IID, PATH, PROJECT_ID, TOKEN, FakeGitLab, web_url
from tests._memory_secret_store import store_holding

MR_URL = web_url("merge_requests", MR_IID)
ISSUE_URL = web_url("issues", 11)
BILLINGAPI_MR_URL = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/160"
MR_ENDPOINT = f"projects/{PROJECT_ID}/merge_requests/{MR_IID}"


class EditableMergeRequest(FakeGitLab):
    """A merge request whose stored title, description and notes are what the next read returns."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, Any] = {"title": "feat(x): before", "description": "before"}
        self.stored_notes: list[dict[str, Any]] = []

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> Any:
        item = ITEM_ROUTE.fullmatch(route)
        if item and item["kind"] == "merge_requests" and int(item["iid"]) == MR_IID:
            self.fields |= payload if method == "PUT" else {}
            return super()._item("merge_requests", MR_IID) | self.fields
        if route == f"{MR_ENDPOINT}/notes":
            if method == "POST":
                self.stored_notes.append({"id": 900 + len(self.stored_notes), "body": payload["body"]})
                return self.stored_notes[-1]
            return self.stored_notes
        return super()._answer(method, route, payload)


@pytest.mark.usefixtures("cold_config_store")
class PublishToGitLabMergeRequestTests(TestCase):
    def setUp(self) -> None:
        self.gitlab = self.enterContext(EditableMergeRequest())
        self.enterContext(declaring([entry("proj", PATH)]))
        self.host = CodeHostPublishHost(GitLabCodeHost(client=GitLabAPI(token=TOKEN)))

    def write_and_read_back(self, kind: PublishKind, text: str, target: str = MR_URL) -> str | None:
        handle = self.host.write(kind, target, text)
        return self.host.read_back(kind, target, handle)

    def test_a_pr_body_replaces_the_merge_request_description(self) -> None:
        assert self.write_and_read_back(PublishKind.PR_BODY, "the new description") == "the new description"

        assert self.gitlab.fields["description"] == "the new description"

    def test_a_pr_title_replaces_the_merge_request_title(self) -> None:
        assert self.write_and_read_back(PublishKind.PR_TITLE, "feat(x): after") == "feat(x): after"

        assert self.gitlab.fields["title"] == "feat(x): after"

    def test_a_comment_is_posted_as_a_note_on_the_merge_request(self) -> None:
        assert self.write_and_read_back(PublishKind.COMMENT, "a plain note") == "a plain note"

        assert [note["body"] for note in self.gitlab.stored_notes] == ["a plain note"]

    def test_every_write_goes_through_the_forge_write_guard(self) -> None:
        for kind, text in (
            (PublishKind.PR_BODY, "the new description"),
            (PublishKind.PR_TITLE, "feat(x): after"),
            (PublishKind.COMMENT, "a plain note"),
        ):
            self.write_and_read_back(kind, text)

        landed = ForgeWrite.objects.filter(status=ForgeWrite.Status.LANDED, item_iid=MR_IID, project_path=PATH)
        assert sorted(landed.values_list("kind", flat=True)) == ["mr_edit", "mr_edit", "note"]

    def test_a_pr_body_aimed_at_an_issue_still_replaces_the_issue_description(self) -> None:
        self.host.write(PublishKind.PR_BODY, ISSUE_URL, "the issue text")

        (write,) = self.gitlab.writes
        assert (write.method, write.url.path.removeprefix("/api/v4/")) == ("PUT", f"projects/{PROJECT_ID}/issues/11")
        assert self.gitlab.payload(write) == {"description": "the issue text"}

    def test_a_pr_title_aimed_at_an_issue_is_refused(self) -> None:
        with pytest.raises(PublishRefusedError, match="needs a pull request or merge request URL"):
            self.host.write(PublishKind.PR_TITLE, ISSUE_URL, "feat(x): after")

        assert not self.gitlab.writes

    def test_the_host_built_for_an_billingapi_merge_request_can_rewrite_it(self) -> None:
        with store_holding({}, default=TOKEN):
            host = build_publish_host(BILLINGAPI_MR_URL)

        assert isinstance(host.backend, GitLabCodeHost)
        assert isinstance(host.backend, PrTextWriter)
