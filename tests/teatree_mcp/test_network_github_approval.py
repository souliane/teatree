import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django_tasks_db.management.commands.db_worker import Worker
from django_tasks_db.models import DBTaskResult

from teatree.backends.apps import _forge_head_for_url
from teatree.backends.github.read_token import READ_TOKEN_FILE_SETTING, PublishedToken, publish
from teatree.cli.review.mcp_seam import register
from teatree.core.models import ConfigSetting, MergeClear, OnBehalfApproval, OperatorIdentity, ReviewVerdict
from teatree.core.operator_auth import dashboard_roles
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.mcp.http_transport import MCP_PATH, http_app
from teatree.mcp.iap import ASSERTION_HEADER, IapVerifier
from teatree.mcp.server import build_server
from teatree.secret_store.secret_registry import user_secret_id
from teatree.task_queues import CHEAP_TASK_QUEUE, tasks_setting
from tests._declared_repos import declaring, entry
from tests._forge_writer_kit import CrashingTokens, writer_on_socket
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._owner_verb_kit import receipt_keys
from tests.factories import TicketFactory
from tests.teatree_mcp.test_http_transport import (
    _ACCEPT,
    _AUDIENCE,
    _COLLEAGUE_EMAIL,
    _KEYS,
    _assertion,
    _exchange,
    _Overlay,
    _person,
    _result,
    _rpc,
)

_REPO = "example-team/example-app"
_URL = f"https://github.com/{_REPO}/pull/7"
_HEAD = "a" * 40
_OWN_TOKEN = "example-person-approval"


def _github() -> FakeGitHub:
    node = {
        "baseRefName": "main",
        "headRefOid": _HEAD,
        "reviewDecision": "REVIEW_REQUIRED",
        "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "statusCheckRollup": {
                            "contexts": {
                                "pageInfo": {"hasNextPage": False},
                                "nodes": [{"__typename": "StatusContext", "context": "ci", "state": "SUCCESS"}],
                            }
                        }
                    }
                }
            ]
        },
    }
    fake = FakeGitHub(bearer=None, graphql=lambda _query, _variables: {"data": {"repository": {"pullRequest": node}}})
    fake.answer("GET", "/user", {"id": 26, "login": "bo-gh"})
    fake.answer("GET", f"/repos/{_REPO}", {"permissions": {"pull": True}})
    fake.answer(
        "GET",
        f"/repos/{_REPO}/pulls/7",
        {"state": "open", "head": {"sha": _HEAD}, "base": {"ref": "main"}, "user": {"login": "author"}},
    )
    fake.answer("GET", f"/repos/{_REPO}/pulls/7/reviews?per_page=100", [])
    fake.answer("GET", f"/repos/{_REPO}/rules/branches/main", [])
    fake.answer("GET", f"/repos/{_REPO}/branches/main/protection", {})
    fake.answer("POST", f"/repos/{_REPO}/pulls/7/reviews", {"state": "APPROVED"})
    return fake


def _serve_worker(socket: str, done: Event) -> None:
    try:
        while not done.is_set():
            if DBTaskResult.objects.ready().filter(queue_name=CHEAP_TASK_QUEUE).exists():
                break
            done.wait(0.01)
        else:
            return
        with patch.dict(os.environ, {ROLE_SETTING: Role.WORKER, SOCKET_SETTING: socket}):
            Worker(
                queue_names=[CHEAP_TASK_QUEUE],
                interval=0,
                batch=True,
                backend_name="default",
                startup_delay=False,
                max_tasks=1,
                worker_id="approval-worker",
                excluded_queue_names=[],
            ).run()
    finally:
        connections.close_all()


def _project_credentials(directory: str) -> None:
    Path(directory, user_secret_id("github", "bo")).write_text(_OWN_TOKEN, encoding="utf-8")
    read_tokens = Path(directory, "github-read-tokens")
    owner = _REPO.partition("/")[0]
    token = PublishedToken(owner, TOKEN, datetime.now(UTC) + timedelta(hours=1), {"contents": "read"})
    publish([token], read_tokens)
    os.environ[READ_TOKEN_FILE_SETTING] = str(read_tokens)


@override_settings(TASKS=tasks_setting())
class TestNetworkGitHubApproval(TransactionTestCase):
    def test_https_uses_the_workers_writer_and_spends_the_persons_exact_consent(self) -> None:
        register()
        _person("bo", _COLLEAGUE_EMAIL)
        user = get_user_model().objects.get(username="bo")
        dashboard_roles.grant(user.pk, dashboard_roles.DashRole.COLLABORATOR)
        OperatorIdentity.objects.create(user=user, platform="github", handle="bo-gh")
        OperatorIdentity.objects.create(user=user, platform="slack", handle="U-BO")
        ticket = TicketFactory(issue_url=_URL, requested_by="slack:U-BO", role="reviewer")
        ReviewVerdict.objects.create(
            ticket=ticket,
            slug=_REPO,
            pr_id=7,
            reviewed_sha=_HEAD,
            reviewer_identity="cold-reviewer",
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            gh_verify_result="green",
        )
        MergeClear.objects.create(
            ticket=ticket,
            slug=_REPO,
            pr_id=7,
            reviewed_sha=_HEAD,
            reviewer_identity="cold-reviewer",
            blast_class=MergeClear.BlastClass.LOGIC,
            gh_verify_result=MergeClear.VerifyResult.GREEN,
        )
        consent = OnBehalfApproval.record(_URL, "approve", "gitlab:bo")
        later = OnBehalfApproval.record(_URL, "approve", "slack:U-BO")
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=False)
        overlay = _Overlay()
        fake = _github()
        call = _rpc("tools/call", {"name": "review_approve", "arguments": {"repo": _REPO, "mr": 7, "forge": "github"}})
        done = Event()
        with (
            TemporaryDirectory() as secrets,
            patch.dict(os.environ, {ROLE_SETTING: Role.MCP, SOCKET_SETTING: "", "FACTORY_SECRET_DIR": secrets}),
            receipt_keys(),
            declaring([entry("app", _REPO, forge="github")]),
            writer_on_socket(tokens=CrashingTokens()) as (socket, _seen, _answers),
            fake.serving(),
            httpx.Client(transport=httpx.MockTransport(fake._handle)) as api,
            patch.dict(
                "teatree.core.publishing.forge_head._head_readers", dict.fromkeys((False, True), _forge_head_for_url)
            ),
            patch("teatree.forge_client.pool.api.get", side_effect=api.get),
            patch("teatree.forge_writer.transport.pooled_http.request", side_effect=api.request),
            patch("teatree.core.overlay_loader.get_overlay", return_value=overlay),
            patch("teatree.mcp.access.get_all_overlays", return_value={"a": overlay}),
            patch("teatree.mcp.server.get_all_overlays", return_value={"a": overlay}),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            _project_credentials(secrets)
            worker = pool.submit(_serve_worker, socket, done)
            try:
                keys = httpx.MockTransport(lambda _request: httpx.Response(200, json=_KEYS))
                app = http_app(build_server(over_network=True), IapVerifier.for_audience(_AUDIENCE, transport=keys))
                [response] = async_to_sync(_exchange)(
                    app, (("POST", MCP_PATH, call, {**_ACCEPT, ASSERTION_HEADER: _assertion(_COLLEAGUE_EMAIL)}),)
                )
            finally:
                done.set()
                worker.result(timeout=5)

        result = _result(response)["structuredContent"]
        assert result["code"] == 0, result
        [written] = [
            request for request in fake.requests if request.method == "POST" and request.url.path != "/graphql"
        ]
        assert written.headers["Authorization"] == f"Bearer {_OWN_TOKEN}"
        assert json.loads(written.content) == {"commit_id": _HEAD, "event": "APPROVE"}
        consent.refresh_from_db()
        later.refresh_from_db()
        assert consent.consumed_at is not None
        assert later.consumed_at is None
