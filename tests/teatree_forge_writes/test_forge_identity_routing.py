from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock, call, patch

import httpx
import pytest

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.push.fast_push import GlabForge
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writes.glab import guarded_glab
from teatree.forge_writes.guard import ForgeWriteGuard, ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite, GitLabProject
from tests._forge_identity_kit import FACTORY, RULED, IdentityCase


class TestWorkerIdentityRouting(IdentityCase):
    def test_a_patched_glab_create_with_a_record_is_held_before_any_transport(self) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker", "FACTORY_FORGE_WRITER_SOCKET": "/tmp/fixture-writer"}),
            patch("teatree.core.push.fast_push.git.remote_url", return_value=f"https://gitlab.com/{RULED}.git"),
            patch("teatree.core.push.fast_push.unapprovable_author_refusal", return_value=""),
            patch("teatree.core.push.fast_push.GlabForge._owner_token", return_value="worker-placeholder"),
            patch(
                "teatree.core.push.fast_push.run_checked",
                return_value=CompletedProcess([], 0, f'{{"path_with_namespace": "{RULED}"}}', ""),
            ) as glab,
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch.object(ForgeWriterRelay, "_post") as socket,
            patch("httpx.Client.send") as direct,
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            forge = GlabForge(Path("/fixture"))
            for operation, write in (
                ("create", partial(forge.create_pr, branch="feature", title="title", body="one\ntwo")),
            ):
                with self.subTest(operation=operation):
                    ForgeWrite.objects.all().delete()
                    with pytest.raises(
                        ForgeWriteRefusedError, match="held: the ship push of the branch opens"
                    ) as caught:
                        write()
                    row = ForgeWrite.objects.get(kind="capability_missing")
                    assert row.status == "refused"
                    assert row.reason == str(caught.value)
                    assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
                    assert not ForgeWrite.objects.filter(status="landed").exists()
        socket.assert_not_called()
        direct.assert_not_called()
        glab.assert_called_once()
        assert glab.call_args.args[0][:2] == ["glab", "api"]

    def test_bot_authored_glab_writes_preserve_the_exact_payload_without_the_writer(self) -> None:
        url = f"https://gitlab.com/{FACTORY}/-/merge_requests/7"
        run = Mock(return_value=url)
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker", "FACTORY_FORGE_WRITER_SOCKET": "/tmp/fixture-writer"}),
            patch.object(
                GitLabHTTPClient,
                "get_json",
                return_value={
                    "path_with_namespace": FACTORY,
                    "author": {"username": "factory-bot"},
                    "username": "factory-bot",
                },
            ),
            patch.object(ForgeWriterRelay, "_post") as socket,
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            fields = {"source_branch": "feature", "title": "title", "description": "one\ntwo"}
            assert guarded_glab("bot-token", "POST", f"https://gitlab.com/{FACTORY}.git", fields, run) == url
            assert guarded_glab("bot-token", "PUT", url, {"description": "updated"}, run) == url
        assert run.call_args_list == [call(fields), call({"description": "updated"})]
        assert list(ForgeWrite.objects.order_by("pk").values_list("kind", "status", "identity_kind")) == [
            ("mr_create", "landed", "bot_account"),
            ("mr_edit", "landed", "bot_account"),
        ]
        socket.assert_not_called()

    def test_a_user_lane_without_a_writer_socket_refuses_before_any_transport(self) -> None:
        endpoint = "projects/example-group%2Fexample-product/merge_requests"
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "_post") as socket,
            patch("teatree.core.push.fast_push.run_checked") as glab,
            patch("httpx.Client.send") as direct,
            pytest.raises(ForgeWriteRefusedError, match="held: the ship push of the branch opens") as caught,
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", endpoint, {"title": "title", "source_branch": "feature"}, direct
            )
        direct.assert_not_called()
        socket.assert_not_called()
        glab.assert_not_called()
        row = ForgeWrite.objects.get(kind="capability_missing")
        assert row.status == "refused"
        assert row.reason == str(caught.value)
        assert "Developer" not in row.reason
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
        assert not ForgeWrite.objects.filter(status="landed").exists()

    def test_an_edit_of_an_open_product_merge_request_reaches_the_writer_with_its_squash_flag(self) -> None:
        endpoint = "projects/example-group%2Fexample-product/merge_requests/7"
        edit = {"description": "the whole change", "squash": True}
        written = httpx.Response(200, json={"status": 200, "body": {"iid": 7}})
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker", "FACTORY_FORGE_WRITER_SOCKET": "/tmp/fixture-writer"}),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "_post", return_value=written) as socket,
            patch("httpx.Client.send") as direct,
        ):
            response = ForgeWriteGuard(GitLabHTTPClient(token="")).write("PUT", endpoint, edit, direct)
        assert response.status_code == 200
        direct.assert_not_called()
        socket.assert_called_once()
        sent = socket.call_args.args[0]
        assert (sent["method"], sent["endpoint"], sent["payload"]) == ("PUT", endpoint, edit)
        row = ForgeWrite.objects.get(kind="mr_edit")
        assert (row.status, row.identity_kind) == ("landed", "user_fallback")
        assert not ForgeWrite.objects.filter(kind="capability_missing").exists()

    def test_an_edit_of_an_open_product_merge_request_carries_no_labels(self) -> None:
        endpoint = "projects/example-group%2Fexample-product/merge_requests/7"
        written = httpx.Response(200, json={"status": 200, "body": {"iid": 7}})
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker", "FACTORY_FORGE_WRITER_SOCKET": "/tmp/fixture-writer"}),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "_post", return_value=written) as socket,
            patch("httpx.Client.send") as direct,
        ):
            edit = {"description": "the whole change", "add_labels": "needs-triage"}
            ForgeWriteGuard(GitLabHTTPClient(token="")).write("PUT", endpoint, edit, direct)
        assert socket.call_args.args[0]["payload"] == {"description": "the whole change"}
        direct.assert_not_called()

    def test_numeric_project_mapping_keeps_factory_mr_writes_direct(self) -> None:

        GitLabProject.objects.learn(41, FACTORY)
        endpoint = "projects/41/merge_requests"
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch.object(GitLabHTTPClient, "get_json", return_value={"path_with_namespace": FACTORY}),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "_post") as socket,
            patch(
                "httpx.Client.send",
                return_value=httpx.Response(
                    201, json={"web_url": "https://gitlab.com/example/factory/-/merge_requests/7"}
                ),
            ) as direct,
        ):
            response = ForgeWriteGuard(GitLabHTTPClient(token="")).write("POST", endpoint, {"title": "title"}, direct)
        assert response.status_code == 201
        assert sum(call.args == ({"title": "title"},) for call in direct.call_args_list) == 1
        socket.assert_not_called()
