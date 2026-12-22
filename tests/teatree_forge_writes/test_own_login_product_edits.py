"""A personal instance edits an open product merge request under its owner's login, and nothing else of it."""

from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.forge_identity.entries import user_entry
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.seam_default.connectors_facet import ForgeWritesHook
from teatree.utils.secrets import write_pass
from tests._declared_repos import declaring
from tests._forge_identity_kit import RULED, IdentityCase, personal_without_a_writer

MR_URL = f"https://gitlab.com/{RULED}/-/merge_requests/7"
ITEM = f"projects/{quote(RULED, safe='')}/merge_requests/7"
OWNER = "operator"
OWNER_TOKEN = "owner-login-fixture"
HOST_TOKEN = "host-login-fixture"


class ProductMergeRequest:
    def __init__(self, state: str) -> None:
        self.state = state
        self.writes: list[tuple[str, str, bytes]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            self.writes.append((request.method, request.headers.get("PRIVATE-TOKEN", ""), request.content))
            return httpx.Response(200, json={"web_url": MR_URL, "iid": 7, "state": self.state}, request=request)
        if request.url.path.endswith("/user"):
            return httpx.Response(200, json={"id": 99, "username": "host-login"}, request=request)
        body = {"web_url": MR_URL, "iid": 7, "state": self.state, "author": {"username": OWNER}}
        return httpx.Response(200, json=body, request=request)


class TestAPersonalInstanceEditsAnOpenProductMergeRequestOnly(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        write_pass(user_entry(OWNER), OWNER_TOKEN)
        self.enterContext(personal_without_a_writer())
        self.enterContext(patch.dict("os.environ", {"FACTORY_ROLE": "worker"}))
        self.enterContext(
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw))
        )
        self.enterContext(patch("teatree.forge_writes.log_line.post_text", return_value=True))
        self.enterContext(patch("teatree.backends.gitlab.http_client.forge_write_hook", return_value=ForgeWritesHook()))

    @staticmethod
    def _put(gitlab: ProductMergeRequest, payload: dict[str, object]) -> None:
        with patch("httpx.Client.send", side_effect=lambda request, **_kw: gitlab.answer(request)):
            GitLabHTTPClient(token=HOST_TOKEN).put_json(ITEM, payload)

    def test_the_description_and_squash_of_an_open_product_merge_request_go_out_under_the_owners_login(self) -> None:
        gitlab = ProductMergeRequest("opened")

        self._put(gitlab, {"description": "the whole change", "squash": False})

        assert [(method, token) for method, token, _body in gitlab.writes] == [("PUT", OWNER_TOKEN)]

    def test_a_reopen_of_a_closed_product_merge_request_is_never_sent(self) -> None:
        gitlab = ProductMergeRequest("closed")
        with pytest.raises(ForgeWriteRefusedError):
            self._put(gitlab, {"state_event": "reopen"})
        assert gitlab.writes == []

    def test_a_target_branch_change_on_a_product_merge_request_is_never_sent(self) -> None:
        gitlab = ProductMergeRequest("opened")
        with pytest.raises(ForgeWriteRefusedError, match="carries only"):
            self._put(gitlab, {"target_branch": "release"})
        assert gitlab.writes == []

    def test_the_description_of_a_merged_product_merge_request_is_never_rewritten(self) -> None:
        gitlab = ProductMergeRequest("merged")
        with pytest.raises(ForgeWriteRefusedError, match="merged"):
            self._put(gitlab, {"description": "the whole change"})
        assert gitlab.writes == []

    def test_a_merge_request_whose_repository_class_cannot_be_read_is_never_edited(self) -> None:
        gitlab = ProductMergeRequest("opened")
        with declaring(readable=False), pytest.raises(ForgeWriteRefusedError, match="repos row could not be read"):
            self._put(gitlab, {"description": "the whole change"})
        assert gitlab.writes == []
