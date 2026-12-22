"""Product writes reach GitLab through the forge writer. Core sends other writes directly."""

import json
import os
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from django.test import TestCase

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.overlay_loader import get_overlay
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay, ForgeWriterUnavailableError
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.tokens import BotTokenStore
from teatree.forge_writes.glab import guarded_glab
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite, GitLabProject
from teatree.seam_default import overlay_settings
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.secrets import SecretStoreError
from tests._declared_repos import RULED_ACTIONS, declaring, entry
from tests._forge_write_kit import FakeSlackLog
from tests._forge_writer_kit import CrashingTokens, Seen, token_store_forge, token_store_learns, writer_on_socket

PRODUCT = "example-group/example-product"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
FACTORY = "example-group/tooling/example-factory"
WRITER_TOKEN = "writer-bot-canary"
BOT = "factory-bot-canary"
RESOLVER_BOT = "resolver-bot-canary"
RESOLVER_OWNER = "resolver-owner-canary"
GITLAB_API = "https://gitlab.com/api/v4"
GCLOUD_REFUSED = "gcloud exited 1"
PRODUCT_NOTE = "projects/example-group%2Fexample-product/merge_requests/7/notes"
LEARNT_NOTE = "projects/1001/merge_requests/7/notes"
FORGE_SOCKET = "FACTORY_FORGE_WRITER_SOCKET"
GUARDED_CALLS = (
    "teatree.backends.gitlab.http_client.GitLabHTTPClient._post",
    "teatree.backends.gitlab.http_client.GitLabHTTPClient._put",
    "teatree.backends.gitlab.http_client.GitLabHTTPClient._delete",
)


def _writer_tokens() -> BotTokenStore:
    return BotTokenStore(fetch=lambda: WRITER_TOKEN, api=GITLAB_API)


@contextmanager
def local_sends() -> Generator[list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def recorder(method: str) -> Callable[..., httpx.Response]:
        def send(url: str, *, headers: dict[str, str], **kwargs: object) -> httpx.Response:
            request = httpx.Request(method, url, headers=headers, json=kwargs.get("json"))
            sent.append(request)
            return httpx.Response(201, json={"id": 1}, request=request)

        return send

    def read(url: str, *, headers: dict[str, str], **kwargs: object) -> httpx.Response:
        if url.endswith("/projects/10002"):
            return httpx.Response(200, json={"path_with_namespace": FACTORY}, request=httpx.Request("GET", url))
        if url.endswith("/projects/example-group%2Fother"):
            return httpx.Response(
                200, json={"path_with_namespace": "example-group/other"}, request=httpx.Request("GET", url)
            )
        return token_store_forge(url, headers=headers, **kwargs)

    with (
        patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(read)),
        patch("teatree.utils.forge_http.ForgeSession.post", staticmethod(recorder("POST"))),
        patch("teatree.utils.forge_http.ForgeSession.put", staticmethod(recorder("PUT"))),
        patch("teatree.utils.forge_http.ForgeSession.delete", staticmethod(recorder("DELETE"))),
        patch("teatree.utils.forge_http.ForgeSession.upload", staticmethod(recorder("POST"))),
    ):
        yield sent


@contextmanager
def deployed_worker(*, socket: str | None = None, role: str = "worker") -> Generator[None]:
    environment = {"FACTORY_ROLE": role, FORGE_SOCKET: socket or ""}
    with patch.dict(os.environ, environment):
        yield


@contextmanager
def writer_venue(
    *, role: str = "worker", socket_set: bool = True, tokens: BotTokenStore | CrashingTokens | None = None
) -> Generator[tuple[Seen, list[httpx.Request]]]:
    with (
        token_store_learns(),
        writer_on_socket(tokens=tokens or _writer_tokens()) as (path, seen, _answers),
        deployed_worker(socket=path if socket_set else None, role=role),
        local_sends() as local,
    ):
        yield seen, local


def _tokens_carried(requests: list[httpx.Request]) -> list[str]:
    return [request.headers["private-token"] for request in requests]


class RelayCase(TestCase):
    def setUp(self) -> None:
        self.slack = FakeSlackLog()
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=self.slack))
        # These tests are about where a write goes, not the config store: a neighbouring test in the same worker can
        # leave it unreadable, and core's guard then refuses the write before routing is asked.


class TestAProductNoteOnALearntId(RelayCase):
    def test_it_reaches_gitlab_only_from_the_writer_under_the_bots_token(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)

        with writer_venue() as (seen, local):
            created = GitLabHTTPClient(token=BOT).post_json(LEARNT_NOTE, {"body": "fine"})

        assert created == {"id": 5150}
        assert local == []
        assert _tokens_carried(seen.gitlab) == [WRITER_TOKEN]
        assert json.loads(seen.gitlab[0].content) == {"body": "fine"}
        (on_socket,) = seen.socket_requests
        assert not {"private-token", "authorization", "cookie"} & on_socket.keys()
        assert BOT not in json.dumps(on_socket)

    def test_the_guard_records_it_and_leaves_the_log_line_to_the_writer(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)

        with writer_venue() as (seen, _local):
            GitLabHTTPClient(token=BOT).post_json(LEARNT_NOTE, {"body": "fine"})
            written_by_the_writer = [entry.kind for entry in seen.ledger.latest(5)]

        (row,) = ForgeWrite.objects.all()
        assert (row.status, row.kind, row.project_path) == (ForgeWrite.Status.LANDED, "note", PRODUCT)
        assert row.url == f"https://gitlab.com/{PRODUCT}/-/merge_requests/7#note_5150"
        assert list(ForgeWrite.objects.unlogged()) == []
        assert self.slack.lines == []
        assert written_by_the_writer == ["note"]

    def test_the_text_the_relay_is_handed_has_no_line_start_quick_action(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        relayed = httpx.Response(201, json={"id": 1}, request=httpx.Request("POST", f"{GITLAB_API}/{LEARNT_NOTE}"))

        with writer_venue(), patch.object(ForgeWriterRelay, "send", return_value=relayed) as send:
            GitLabHTTPClient(token=BOT).post_json(LEARNT_NOTE, {"body": "fine\n/close"})

        send.assert_called_once_with("POST", LEARNT_NOTE, {"body": "fine\n\\/close"})

    @pytest.mark.usefixtures("write_log_channel")
    def test_the_guard_s_cap_counts_it_and_refuses_the_next_before_the_socket(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        client = GitLabHTTPClient(token=BOT)

        with (
            patch.object(get_overlay(FACTORY_OVERLAY).config, "forge_write_cap_per_item_per_hour", 1),
            writer_venue() as (seen, local),
        ):
            client.post_json(LEARNT_NOTE, {"body": "one"})
            with pytest.raises(ForgeWriteRefusedError, match="1 writes per item per hour"):
                client.post_json(LEARNT_NOTE, {"body": "two"})

        assert (len(seen.socket_requests), len(seen.gitlab), local) == (1, 1, [])
        assert [line for line in self.slack.lines if line.startswith("refused note")]

    def test_the_guard_refuses_a_label_edit_before_the_socket(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)

        with writer_venue() as (seen, local), pytest.raises(ForgeWriteRefusedError, match="replaces every label"):
            GitLabHTTPClient(token=BOT).put_json("projects/1001/merge_requests/7", {"labels": "x"})

        assert (seen.socket_requests, seen.gitlab, local) == ([], [], [])

    def test_a_numeric_id_nobody_learnt_and_gitlab_cannot_name_is_refused_unsent(self) -> None:
        with (
            writer_venue() as (seen, local),
            patch.object(GitLabHTTPClient, "get_json", side_effect=httpx.ConnectError("down")),
            pytest.raises(ForgeWriteRefusedError, match="project 9999 could not be resolved to a path"),
        ):
            GitLabHTTPClient(token=BOT).post_json("projects/9999/merge_requests/7/notes", {"body": "x"})

        assert (seen.socket_requests, seen.gitlab, local) == ([], [], [])

    def test_a_factory_note_is_core_s_own_send_whatever_the_bot_secret_store_holds(self) -> None:
        GitLabProject.objects.learn(10002, FACTORY)
        stores = {
            "holds the bot token": Mock(return_value=BOT),
            "holds nothing": Mock(return_value=""),
            "is wedged": Mock(side_effect=SecretStoreError("wedged keyring")),
        }

        for state, secret_reads in stores.items():
            with (
                self.subTest(state),
                writer_venue() as (seen, local),
                patch("teatree.utils.secrets.read_pass", secret_reads),
            ):
                GitLabHTTPClient(token=BOT).post_json("projects/10002/issues/485/notes", {"body": "x"})

                assert _tokens_carried(local) == [BOT]
                assert seen.socket_requests == []
                secret_reads.assert_not_called()


@pytest.mark.usefixtures("write_log_channel")
class TestAProductWriteTheGuardRefuses(RelayCase):
    def test_it_is_recorded_and_logged_by_the_worker_and_never_reaches_the_socket(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        item = PRODUCT_NOTE.removesuffix("/notes")
        glab = Mock()
        # A refusal for a missing identity also records and posts the factory's own access request, so
        # that case writes the request row beside the refused write row.
        refused = {
            "an approval": (
                "approve is refused on",
                1,
                lambda: GitLabHTTPClient(token=BOT).post_status(f"{item}/approve"),
            ),
            "a merge": (
                "merge is refused on",
                1,
                lambda: GitLabHTTPClient(token=BOT).put_json(f"{item}/merge", {}),
            ),
            "a glab merge request create with no bot or user identity": (
                "capability_missing",
                2,
                lambda: guarded_glab(
                    BOT, "POST", f"https://gitlab.com/{PRODUCT}.git", {"title": "t", "description": "d"}, glab
                ),
            ),
        }

        for case, (reason, rows, call) in refused.items():
            rows_before, lines_before = ForgeWrite.objects.count(), len(self.slack.lines)
            with self.subTest(case), writer_venue() as (seen, local):
                with pytest.raises(ForgeWriteRefusedError, match=reason):
                    call()

                assert (seen.socket_requests, seen.gitlab, local) == ([], [], [])
                new_rows = ForgeWrite.objects.order_by("pk")[rows_before:]
                assert len(new_rows) == rows
                assert all(row.status == ForgeWrite.Status.REFUSED for row in new_rows)
                assert rows == 1 or new_rows[0].kind == "capability_missing"
                assert [line.split(" ")[0] for line in self.slack.lines[lines_before:]] == ["refused"] * rows
                glab.assert_not_called()


class TestAProductWriteTheWriterSends(RelayCase):
    def test_a_note_deletion_is_relayed_and_an_approval_or_a_merge_never_leaves_the_worker(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        item = PRODUCT_NOTE.removesuffix("/notes")

        with writer_venue() as (seen, local):
            for refused in (
                lambda: GitLabHTTPClient(token=BOT).post_status(f"{item}/approve"),
                lambda: GitLabHTTPClient(token=BOT).put_json(f"{item}/merge", {}),
            ):
                with pytest.raises(ForgeWriteRefusedError, match="sent only by the forge writer's own"):
                    refused()
            GitLabHTTPClient(token=BOT).delete(f"{PRODUCT_NOTE}/3")

            assert local == []
            assert [(entry.kind, entry.status) for entry in seen.ledger.latest(5)] == [("note_delete", "landed")]
            assert set(_tokens_carried(seen.gitlab)) == {WRITER_TOKEN}


class TestAnImageOrClipUploadTheWriterSends(RelayCase):
    def picture(self, name: str, content: bytes) -> Path:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / name
        path.write_bytes(content)
        return path

    def test_it_reaches_gitlab_only_from_the_writer_and_returns_the_markdown_url(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        picture = self.picture("evidence.png", PNG)

        with writer_venue() as (seen, local):
            uploaded = GitLabHTTPClient(token=BOT).upload_file(1001, str(picture))
            written_by_the_writer = [(entry.kind, entry.status) for entry in seen.ledger.latest(5)]

        assert local == []
        assert uploaded == {"id": 5150}
        (outbound,) = seen.gitlab
        assert str(outbound.url) == f"{GITLAB_API}/projects/1001/uploads"
        assert outbound.headers["private-token"] == WRITER_TOKEN
        assert PNG in outbound.content
        assert written_by_the_writer == [("upload", "landed")]

    def test_a_short_clip_is_relayed_the_same_way(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        clip = self.picture("video.webm", b"\x1a\x45\xdf\xa3" + bytes(64))

        with writer_venue() as (seen, local):
            uploaded = GitLabHTTPClient(token=BOT).upload_file(1001, str(clip))

        assert (uploaded, local) == ({"id": 5150}, [])
        (outbound,) = seen.gitlab
        assert b"Content-Type: video/webm" in outbound.content

    def test_the_guard_counts_it_and_leaves_the_log_line_to_the_writer(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        picture = self.picture("evidence.png", PNG)

        with writer_venue():
            GitLabHTTPClient(token=BOT).upload_file(1001, str(picture))

        (row,) = ForgeWrite.objects.all()
        assert (row.status, row.kind, row.project_path) == (ForgeWrite.Status.LANDED, "upload", PRODUCT)
        assert self.slack.lines == []

    def test_a_file_that_is_not_an_image_is_refused_before_the_socket(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        notes = self.picture("notes.png", b"plain text")

        with (
            writer_venue() as (seen, local),
            pytest.raises(ForgeWriterRefusedError, match="does not start like a PNG"),
        ):
            GitLabHTTPClient(token=BOT).upload_file(1001, str(notes))

        assert (seen.socket_requests, seen.gitlab, local) == ([], [], [])

    def test_a_factory_repository_upload_is_core_s_own_send(self) -> None:
        GitLabProject.objects.learn(10002, FACTORY)
        picture = self.picture("evidence.png", PNG)

        with writer_venue() as (seen, local):
            GitLabHTTPClient(token=BOT).upload_file(10002, str(picture))

        assert (seen.socket_requests, _tokens_carried(local)) == ([], [BOT])


class TestAProductWriteTheWriterRefuses(RelayCase):
    def test_a_project_gitlab_does_not_show_the_bot_is_refused_and_logged_by_the_writer(self) -> None:
        self.enterContext(declaring([entry("other", "example-group/other")]))
        other = "projects/example-group%2Fother/merge_requests/7/notes"

        with writer_venue() as (seen, local):
            with pytest.raises(ForgeWriterRefusedError, match="no write token"):
                GitLabHTTPClient(token=BOT).post_json(other, {"body": "x"})

            assert (local, seen.gitlab) == ([], [])
            assert [entry.status for entry in seen.ledger.latest(5)] == ["refused"]

        assert self.slack.lines == []
        assert ForgeWrite.objects.get().status == ForgeWrite.Status.FAILED

    def test_with_the_write_secret_unreadable_it_is_refused_and_nothing_carries_a_token(self) -> None:
        def unreadable() -> str:
            raise SecretUnreadableError(GCLOUD_REFUSED)

        unreadable_tokens = BotTokenStore(fetch=unreadable, api=GITLAB_API)

        with (
            writer_venue(tokens=unreadable_tokens) as (seen, local),
            pytest.raises(ForgeWriterRefusedError, match="no write token"),
        ):
            GitLabHTTPClient(token=BOT).post_json(PRODUCT_NOTE, {"body": "x"})

        assert (local, seen.gitlab) == ([], [])

    def test_with_the_writer_answering_a_page_it_is_unavailable_and_nothing_carries_a_token(self) -> None:
        with writer_venue(tokens=CrashingTokens()) as (seen, local), pytest.raises(ForgeWriterUnavailableError):
            GitLabHTTPClient(token=BOT).post_json(PRODUCT_NOTE, {"body": "x"})

        assert (local, seen.gitlab) == ([], [])

    def test_with_the_writer_absent_it_is_unavailable_and_nothing_carries_a_token(self) -> None:
        socket_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

        with (
            deployed_worker(socket=str(socket_dir / "absent.sock")),
            local_sends() as local,
            pytest.raises(ForgeWriterUnavailableError),
        ):
            GitLabHTTPClient(token=BOT).post_json(PRODUCT_NOTE, {"body": "x"})

        assert local == []
        assert ForgeWrite.objects.get().status == ForgeWrite.Status.FAILED


class TestAProductNoteOutsideTheDeployedWorker(RelayCase):
    def test_it_is_core_s_own_send(self) -> None:
        outside = {
            "no writer socket": (False, "worker", GITLAB_API),
            "the writer itself": (True, "forge-writer", GITLAB_API),
            "a host that is not gitlab.com": (True, "worker", "https://gitlab.example/api/v4"),
        }

        for case, (socket, role, base_url) in outside.items():
            with self.subTest(case), writer_venue(role=role, socket_set=socket) as (seen, local):
                GitLabHTTPClient(token=BOT, base_url=base_url).post_json(PRODUCT_NOTE, {"body": "x"})

                assert [str(request.url) for request in local] == [f"{base_url}/{PRODUCT_NOTE}"]
                assert _tokens_carried(local) == [BOT]
                assert seen.socket_requests == []


def _stored_tokens() -> dict[str, str]:
    return {
        overlay_settings.GITLAB_TOKEN_PASS_KEY: RESOLVER_OWNER,
        overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY: RESOLVER_BOT,
    }


class TestOneFactoryPredicate(RelayCase):
    def test_the_resolver_and_the_routing_ask_it(self) -> None:
        with (
            declaring([entry("example-product", PRODUCT, actions=[*RULED_ACTIONS, "write_as_bot"])]),
            patch("teatree.utils.secrets.read_pass", side_effect=_stored_tokens().__getitem__),
            writer_venue() as (seen, local),
        ):
            authored_with = DefaultOverlayConfig().get_gitlab_token_for_remote(f"https://gitlab.com/{PRODUCT}.git")
            GitLabHTTPClient(token=BOT).post_json(PRODUCT_NOTE, {"body": "x"})

        assert authored_with == RESOLVER_BOT
        assert _tokens_carried(local) == [BOT]
        assert seen.socket_requests == []


class TestWriterProjectLabels(RelayCase):
    def test_the_writer_admits_project_labels_with_the_issue_grant(self) -> None:
        with (
            declaring([entry("product", PRODUCT, actions=["read", "write_issue"])]),
            writer_venue() as (seen, _local),
        ):
            relay = ForgeWriterRelay.for_venue()
            assert relay is not None
            response = relay.send("POST", "projects/1001/labels", {"name": "nit", "color": "#333333"})
        assert response.status_code == 201
        assert len(seen.gitlab) == 1

    def test_worker_and_writer_agree_on_the_project_label_grant(self) -> None:
        GitLabProject.objects.learn(1001, PRODUCT)
        with (
            declaring([entry("product", PRODUCT, actions=["read", "write_issue"], product_workflow=True)]),
            writer_venue() as (seen, local),
        ):
            response = GitLabHTTPClient(token=BOT).post_status(
                "projects/1001/labels", {"name": "nit", "color": "#333333"}
            )
        assert response == 201
        assert local == []
        assert len(seen.gitlab) == 1


class TestDiscussionNoteResolution(RelayCase):
    def test_discussion_note_resolution_uses_the_comment_grant_at_both_sends(self) -> None:
        endpoint = "projects/1001/merge_requests/7/discussions/abc/notes/42"
        GitLabProject.objects.learn(1001, PRODUCT)
        with (
            declaring([entry("product", PRODUCT, actions=["read", "comment"], product_workflow=True)]),
            writer_venue() as (seen, local),
        ):
            status = GitLabHTTPClient(token=BOT).put_status(endpoint, {"resolved": False})
        assert status == 201
        assert len(seen.gitlab) == 1
        assert local == []

    def test_generic_write_grant_does_not_authorize_discussion_note_resolution(self) -> None:
        endpoint = "projects/1001/merge_requests/7/discussions/abc/notes/42"
        GitLabProject.objects.learn(1001, PRODUCT)
        with (
            declaring([entry("product", PRODUCT, actions=["read", "write_repository"], product_workflow=True)]),
            writer_venue() as (seen, local),
            patch.object(
                GitLabHTTPClient, "get_json", return_value={"author": {"username": BOT}, "path_with_namespace": PRODUCT}
            ),
            pytest.raises(ForgeWriteRefusedError, match="with the comment action"),
        ):
            GitLabHTTPClient(token=BOT).put_status(endpoint, {"resolved": False})
        assert seen.gitlab == []
        assert local == []
