"""What the dashboard's own set-up obtained is stored through the secret writer and readable at once."""

import base64
import html
import json
import os
import socketserver
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client, TestCase

from teatree.agent_sandbox.kube_api import KubeApi
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.secret_store import set_up_secret
from teatree.secret_writer.client import PutResult, SecretWriterClient, SecretWriterError
from teatree.secret_writer.kubernetes_store import KubernetesSecretStore
from teatree.secret_writer.server import SecretWriterServer
from teatree.utils.secrets import SecretStoreError, read_pass, secret_writable, write_pass
from tests._factory_store_fakes import CANARY, fake_venue
from tests._github_sign_in_fake import BEHIND_A_PROXY, GITHUB_FORM, Account, Browser, SignInGitHub
from tests.teatree_dash.signed_in import signed_in

_NAME = "github/oauth-app"
_CONTAINER = "factory-github-oauth-client-secret"
_CLOCK = "teatree.secret_store.set_up_secret.time.monotonic"


@pytest.mark.real_secret_store
class TestTheSignInAppSSecret(TestCase):
    def setUp(self) -> None:
        self.venue = self.enterContext(fake_venue())
        self.addCleanup(set_up_secret.forget_stored)

    def test_it_reads_back_before_the_mounted_file_shows_it_and_from_that_file_afterwards(self) -> None:
        self.venue.mount_file(_CONTAINER, "put in by hand")
        with (
            patch.object(SecretWriterClient, "put_set_up", return_value=PutResult(_CONTAINER, "2")) as put,
            patch(_CLOCK, return_value=100.0),
        ):
            assert write_pass(_NAME, CANARY)
            assert read_pass(_NAME) == CANARY
        put.assert_called_once_with(_CONTAINER, CANARY)

        self.venue.mount_file(_CONTAINER, "what the mount shows now")
        with patch(_CLOCK, return_value=100.0 + 601.0):
            assert read_pass(_NAME) == "what the mount shows now"

    def test_a_refusal_keeps_nothing_and_never_repeats_the_value(self) -> None:
        refusal = SecretWriterError("the cluster refused to store the secret in factory-sign-in", status=502)
        with (
            patch.object(SecretWriterClient, "put_set_up", side_effect=refusal),
            pytest.raises(SecretStoreError, match="factory-sign-in") as refused,
        ):
            write_pass(_NAME, CANARY)

        assert CANARY not in str(refused.value)
        assert read_pass(_NAME) == ""

    def test_it_is_writable_exactly_while_the_writer_would_take_it(self) -> None:
        for refusal in (None, SecretWriterError("the secret writer is unavailable", status=503)):
            with (
                self.subTest(refusal=refusal),
                patch.object(SecretWriterClient, "check_set_up", side_effect=refusal) as check,
            ):
                assert secret_writable(_NAME) is (refusal is None)
                check.assert_called_once_with(_CONTAINER)


class Cluster(ThreadingHTTPServer):
    """The cluster's API as the secret writer meets it: Secrets by name, and whether its account may patch them."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ClusterHandler)
        self.secrets: dict[str, dict[str, str]] = {"factory-sign-in": {}}
        self.may_patch = True


class _ClusterHandler(BaseHTTPRequestHandler):
    def do_PATCH(self) -> None:
        cluster = cast("Cluster", self.server)
        address = urlsplit(self.path)
        name = address.path.removeprefix("/api/v1/namespaces/teatree/secrets/")
        wanted = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        # As in Kubernetes, the right is judged before anybody learns whether the Secret exists.
        if not cluster.may_patch:
            self._answer(403, {"message": f"secrets {name!r} is forbidden"})
        elif name not in cluster.secrets:
            self._answer(404, {"message": f"secrets {name!r} not found"})
        else:
            data = {**cluster.secrets[name], **wanted.get("data", {})}
            if parse_qs(address.query).get("dryRun") != ["All"]:
                cluster.secrets[name] = data
            self._answer(200, {"metadata": {"resourceVersion": "7"}, "data": data})

    def _answer(self, status: int, document: dict[str, object]) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, *args: object, **kwargs: object) -> None:
        del args, kwargs


@contextmanager
def _served(server: socketserver.BaseServer) -> Iterator[None]:
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.real_secret_store
class TestConnectingGitHubOnACluster(TestCase):
    """From the button to the Secret: the page, the writer's socket and the cluster's API, with GitHub alone a fake."""

    def setUp(self) -> None:
        self.venue = self.enterContext(fake_venue())
        self.addCleanup(set_up_secret.forget_stored)
        self.enterContext(BEHIND_A_PROXY)
        self.github = self.enterContext(SignInGitHub().serving())
        self.ada = Browser(signed_in("ada", DashRole.ADMIN))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sign-in-", dir="/tmp")))
        folder.chmod(0o755)
        self.socket = folder / "writer.sock"
        client = partial(SecretWriterClient, self.socket, writer_uid=os.getuid())
        self.enterContext(patch("teatree.secret_writer.client.SecretWriterClient", client))
        self.cluster = Cluster()
        self.enterContext(_served(self.cluster))
        (folder / "token").write_text("writer-account-token", encoding="utf-8")
        self.api = KubeApi(f"http://127.0.0.1:{self.cluster.server_port}", "teatree", folder / "token", None)

    def writer_runs(self) -> None:
        store = KubernetesSecretStore({}, api=self.api)
        self.enterContext(_served(SecretWriterServer(self.socket, store=store, caller_uid=os.getuid())))

    def assert_nobody_is_sent_to_github(self, why: str) -> None:
        page = self.ada.page()

        assert why in html.unescape(page)
        assert "Run the installer again" in page
        assert GITHUB_FORM.search(page) is None
        assert "github.com/settings/apps/new" not in page

    def test_the_app_s_secret_ends_in_the_secret_and_looking_at_the_page_writes_nothing(self) -> None:
        self.writer_runs()
        form = self.ada.form()
        assert self.cluster.secrets == {"factory-sign-in": {}}

        self.ada.get(self.github.confirm_app(*form, Account("ada", 41)))

        assert "GitHub is connected" in self.ada.page()
        kept = {_CONTAINER: base64.b64encode(b"app-secret-0").decode()}
        assert self.cluster.secrets == {"factory-sign-in": kept}
        visitor = Browser(Client())
        start = visitor.get("/login/oauth/github/start/").headers["Location"]
        assert visitor.get(self.github.authorize(start, Account("ada", 41))).status_code == 302

    def test_without_the_secret_the_page_sends_nobody_to_github(self) -> None:
        self.writer_runs()
        self.cluster.secrets.clear()

        self.assert_nobody_is_sent_to_github("the Secret factory-sign-in is missing")
        assert self.cluster.secrets == {}

    def test_without_the_right_to_change_it_the_page_sends_nobody_to_github(self) -> None:
        self.writer_runs()
        self.cluster.may_patch = False

        self.assert_nobody_is_sent_to_github("the secret writer may not change the Secret factory-sign-in")

    def test_with_no_writer_running_the_page_sends_nobody_to_github(self) -> None:
        self.assert_nobody_is_sent_to_github("the secret writer is unavailable")
