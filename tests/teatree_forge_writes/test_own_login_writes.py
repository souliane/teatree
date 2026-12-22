"""A personal instance with no forge writer writes a merge request under its owner's own login, or not at all."""

from unittest.mock import Mock, patch
from urllib.parse import quote

import httpx
import pytest

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.forge_client.gitlab_issues import GitLabIssues
from teatree.forge_identity.entries import user_entry
from teatree.forge_writes.glab import guarded_glab
from teatree.forge_writes.guard import ForgeWriteGuard, ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite
from teatree.seam_default.connectors_facet import ForgeWritesHook
from teatree.utils.secrets import write_pass
from tests._declared_repos import declaring, entry
from tests._forge_identity_kit import IdentityCase, personal_without_a_writer

PROJECT = "example/skills"
MR_URL = f"https://gitlab.com/{PROJECT}/-/merge_requests/7"
ITEM = f"projects/{quote(PROJECT, safe='')}/merge_requests/7"
OWNER = "operator"
OWNER_TOKEN = "owner-login-fixture"
HOST_TOKEN = "host-login-fixture"
UPDATE = {"description": "updated"}


class InstanceGitLab:
    """GitLab behind the instance's client, whose own login is another account than the owner's."""

    def __init__(self, author: str) -> None:
        self.author = author
        self.writes: list[tuple[str, str]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            self.writes.append((request.method, request.headers.get("PRIVATE-TOKEN", "")))
            return httpx.Response(200, json={"web_url": MR_URL, "iid": 7}, request=request)
        if request.url.path.endswith("/user"):
            return httpx.Response(200, json={"id": 99, "username": "host-login"}, request=request)
        body = {"web_url": MR_URL, "iid": 7, "author": {"username": self.author}, "path_with_namespace": PROJECT}
        return httpx.Response(200, json=body, request=request)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.answer))


class TestAPersonalInstanceWritesUnderItsOwnersLogin(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry("skills", PROJECT)]))
        write_pass(user_entry(OWNER), OWNER_TOKEN)
        self.enterContext(personal_without_a_writer())
        self.enterContext(patch.dict("os.environ", {"FACTORY_ROLE": "worker"}))
        identity_reads = patch(
            "teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)
        )
        self.enterContext(identity_reads)
        self.enterContext(patch("teatree.forge_writes.log_line.post_text", return_value=True))
        self.enterContext(patch("teatree.backends.gitlab.http_client.forge_write_hook", return_value=ForgeWritesHook()))

    @staticmethod
    def edit(gitlab: InstanceGitLab) -> None:
        with patch("httpx.Client.send", side_effect=lambda request, **_kw: gitlab.answer(request)):
            GitLabHTTPClient(token=HOST_TOKEN).put_json(ITEM, {"description": "updated"})

    def test_an_edit_of_the_owners_merge_request_goes_out_under_the_owners_login(self) -> None:
        gitlab = InstanceGitLab(author=OWNER)

        self.edit(gitlab)

        assert gitlab.writes == [("PUT", OWNER_TOKEN)]
        written = ForgeWrite.objects.get(kind="mr_edit")
        assert (written.status, written.identity_kind, written.account) == ("landed", "user_fallback", OWNER)

    def test_an_edit_of_a_colleagues_merge_request_is_refused_and_nothing_is_sent(self) -> None:
        gitlab = InstanceGitLab(author="a-colleague")

        with pytest.raises(ForgeWriteRefusedError, match="authored by a-colleague"):
            self.edit(gitlab)

        assert gitlab.writes == []

    def test_a_glab_create_that_can_only_go_out_under_another_login_is_refused_before_it_runs(self) -> None:
        run = Mock(return_value=MR_URL)
        fields = {"source_branch": "feature", "title": "title", "description": "body"}

        with pytest.raises(ForgeWriteRefusedError, match=f"not under {OWNER}'s own login"):
            guarded_glab(HOST_TOKEN, "POST", f"https://gitlab.com/{PROJECT}.git", fields, run)

        run.assert_not_called()
        refused = ForgeWrite.objects.get(kind="mr_create")
        assert refused.status == "refused"
        assert HOST_TOKEN not in refused.reason
        assert OWNER_TOKEN not in refused.reason

    def test_a_merge_request_update_through_the_issue_client_goes_out_under_its_matching_login(self) -> None:
        gitlab = InstanceGitLab(author=OWNER)

        GitLabIssues(token=OWNER_TOKEN, client=gitlab.client()).update(PROJECT, 7, UPDATE, kind="merge_requests")

        assert gitlab.writes == [("PUT", OWNER_TOKEN)]
        assert ForgeWrite.objects.get(kind="mr_edit").status == "landed"

    def test_a_merge_request_update_through_the_issue_client_under_another_login_is_refused(self) -> None:
        gitlab = InstanceGitLab(author=OWNER)

        with pytest.raises(ForgeWriteRefusedError, match=f"not under {OWNER}'s own login"):
            GitLabIssues(token=HOST_TOKEN, client=gitlab.client()).update(PROJECT, 7, UPDATE, kind="merge_requests")

        assert gitlab.writes == []

    def test_a_sender_that_does_not_say_which_login_it_sends_under_is_refused(self) -> None:
        send, gitlab = Mock(), InstanceGitLab(author=OWNER)

        with (
            patch("httpx.Client.send", side_effect=lambda request, **_kw: gitlab.answer(request)),
            pytest.raises(ForgeWriteRefusedError, match="does not say which login"),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token=HOST_TOKEN)).write("PUT", ITEM, UPDATE, send)

        send.assert_not_called()
