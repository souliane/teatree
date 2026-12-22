"""The MCP server over HTTPS, driven through the real Starlette app: only an IAP-signed, registered person gets in.

The Google key endpoint is the one boundary replaced (an in-process transport); every other part (the assertion check,
the person lookup, the access table, the tool body and the audit row) is the production path.
"""

import json
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import jwt
import pytest
from asgiref.sync import async_to_sync
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.test import TestCase
from jwt.algorithms import ECAlgorithm
from starlette.applications import Starlette

from teatree.backends.types import Service
from teatree.core import notify as notify_module
from teatree.core.models import ConfigSetting, McpCallAudit, OperatorIdentity, SendAudit, Task
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.core.send_proxy import SendRequest, channel_for_forge, route_send
from teatree.mcp.access import Caller, CallerKind, acting_as
from teatree.mcp.agent_mailbox import MAILBOX_TOOLS
from teatree.mcp.http_transport import HEALTH_PATH, MCP_PATH, http_app
from teatree.mcp.iap import ASSERTION_HEADER, IAP_ISSUER, IapVerifier
from teatree.mcp.run_scope import RunOwn
from teatree.mcp.server import build_server
from teatree.types import AskerLevel
from tests._overlay_hooks import StubOverlay
from tests.factories import TaskFactory, TicketFactory

_AUDIENCE = "/projects/12345/global/backendServices/67890"
_KID = "iap-key-1"
_SIGNING_KEY = ec.generate_private_key(ec.SECP256R1())
_OTHER_KEY = ec.generate_private_key(ec.SECP256R1())
_KEYS = {"keys": [{**ECAlgorithm.to_jwk(_SIGNING_KEY.public_key(), as_dict=True), "kid": _KID, "alg": "ES256"}]}
_ADMIN_EMAIL = "amy@example.com"
_COLLEAGUE_EMAIL = "bo@example.com"
_MAILBOX_ENV = {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "test-token"}
_ACCEPT = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


class _Roles(ConnectorHooks):
    @staticmethod
    def mcp_caller_role(key: str) -> AskerLevel:
        return {"gitlab:amy": AskerLevel.ADMIN, "gitlab:bo": AskerLevel.COLLEAGUE}.get(key, AskerLevel.UNKNOWN)


class _Overlay(_Roles, StubOverlay):
    config = OverlayConfig()


class _EveryServiceOverlay(_Overlay):
    config = OverlayConfig(required_third_party_services=frozenset(Service))


def _assertion(
    email: str = _ADMIN_EMAIL,
    *,
    audience: str = _AUDIENCE,
    expires_in: int = 600,
    key: ec.EllipticCurvePrivateKey = _SIGNING_KEY,
    extra: Mapping[str, object] | None = None,
) -> str:
    now = int(time.time())
    claims = {"iss": IAP_ISSUER, "aud": audience, "iat": now - 5, "exp": now + expires_in, "email": email}
    return jwt.encode({**claims, **(extra or {})}, key, algorithm="ES256", headers={"kid": _KID})


def _signed_up(email: str = "new@example.com", *, email_verified: bool | None = None) -> str:
    verified = {} if email_verified is None else {"email_verified": email_verified}
    return _assertion(email, extra={"hd": email.rpartition("@")[2], **verified})


def _unsigned() -> str:
    now = int(time.time())
    claims = {"iss": IAP_ISSUER, "aud": _AUDIENCE, "iat": now, "exp": now + 600, "email": _ADMIN_EMAIL}
    return jwt.encode(claims, None, algorithm="none", headers={"kid": _KID})


def _rpc(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)}


_INITIALIZE = _rpc(
    "initialize",
    {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "laptop", "version": "1"}},
)


def _person(username: str, email: str) -> None:
    user = get_user_model().objects.create(username=username)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=username)
    OperatorIdentity.objects.create(user=user, platform="google", handle=email)


def _in_slack(username: str, slack_id: str) -> None:
    OperatorIdentity.objects.create(
        user=get_user_model().objects.get(username=username), platform="slack", handle=slack_id
    )


class _HttpCase(TestCase):
    overlay: type[_Overlay] = _Overlay

    def setUp(self) -> None:
        _person("amy", _ADMIN_EMAIL)
        _person("bo", _COLLEAGUE_EMAIL)
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=False)
        overlays = {"a": self.overlay()}
        for target in ("teatree.mcp.access.get_all_overlays", "teatree.mcp.server.get_all_overlays"):
            patcher = patch(target, return_value=overlays)
            patcher.start()
            self.addCleanup(patcher.stop)
        keys = httpx.MockTransport(lambda _request: httpx.Response(200, json=_KEYS))
        self.verifier = IapVerifier.for_audience(_AUDIENCE, transport=keys)

    read_only = False
    over_network = True

    def exchange(self, *requests: tuple[str, str, dict[str, Any] | None, Mapping[str, str]]) -> list[httpx.Response]:
        server = build_server(read_only=self.read_only, over_network=self.over_network)
        return async_to_sync(_exchange)(http_app(server, self.verifier), requests)

    def post(self, body: dict[str, Any], assertion: str | None) -> httpx.Response:
        headers = {**_ACCEPT, **({ASSERTION_HEADER: assertion} if assertion is not None else {})}
        return self.exchange(("POST", MCP_PATH, body, headers))[0]


async def _exchange(
    app: Starlette, requests: tuple[tuple[str, str, dict[str, Any] | None, Mapping[str, str]], ...]
) -> list[httpx.Response]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp.test") as client,
    ):
        return [
            await client.request(method, path, json=body, headers=headers) for method, path, body, headers in requests
        ]


def _result(response: httpx.Response) -> dict[str, Any]:
    return response.json()["result"]


_COLLEAGUE_READS = frozenset(
    {
        "command_search",
        "factory_figures",
        "gate_status",
        "loop_stats",
        "config_setting_get",
        "ticket_list",
        "ticket_search",
        "ticket_get",
        "pr_for_ticket",
        "task_list",
        "question_inbox",
        "worktree_status",
        *(
            f"{forge}_{read}"
            for forge in ("github", "gitlab")
            for read in (
                "current_user",
                "my_prs",
                "review_requested",
                "pr_author",
                "pr_comments",
                "issue",
                "issue_comments",
                "pr_list",
                "pr_diff",
                "pr_checks",
                "pr_commits",
                "repo_get",
                "issue_search",
                "issue_list_assigned",
                "my_merged_prs",
                "pr_get",
            )
        ),
    }
)
_COLLEAGUE_WRITES = frozenset(
    {
        "github_issue_note",
        "gitlab_issue_note",
        "pr_create",
        "question_answer",
        "review_approve",
        "slack_delete",
        "slack_edit",
        "slack_unreact",
    }
)


class _EveryServiceCase(_HttpCase):
    overlay = _EveryServiceOverlay

    def listed(self, email: str) -> set[str]:
        return {tool["name"] for tool in _result(self.post(_rpc("tools/list", {}), _assertion(email)))["tools"]}


class TestTheToolsOfferedToAPerson(_EveryServiceCase):
    def test_an_admin_is_offered_the_question_inbox_and_the_stdio_tools_over_https(self) -> None:
        stdio = {tool.name for tool in async_to_sync(build_server().list_tools)()} - MAILBOX_TOOLS

        assert self.listed(_ADMIN_EMAIL) == stdio | {"question_inbox"}
        assert stdio >= {"config_setting_set", "ticket_clear", "task_create", "ticket_start", "worktree_teardown"}

    def test_a_colleague_is_offered_exactly_the_reads_and_the_writes_on_a_ticket_they_asked_for(self) -> None:
        offered = self.listed(_COLLEAGUE_EMAIL)

        assert offered == _COLLEAGUE_READS | _COLLEAGUE_WRITES

    def test_a_colleague_is_refused_over_https_an_own_scope_write_the_list_does_not_offer(self) -> None:
        task = TaskFactory(ticket=TicketFactory(overlay="t3-teatree", requested_by="gitlab:bo"))

        refused = _result(
            self.post(
                _rpc("tools/call", {"name": "task_fail", "arguments": {"task_id": task.pk, "reason": "x"}}),
                _assertion(_COLLEAGUE_EMAIL),
            )
        )

        assert refused["isError"] is True
        assert refused["content"][0]["text"] == "task_fail refused: only an admin may use it over HTTPS."
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.tool, row.outcome) == ("gitlab:bo", "task_fail", McpCallAudit.Outcome.REFUSED)


class TestASignedInPerson(_HttpCase):
    def test_initializes_and_serves_the_server_named_teatree(self) -> None:
        initialized = self.post(_INITIALIZE, _assertion())

        assert initialized.status_code == 200, initialized.text
        assert _result(initialized)["serverInfo"]["name"] == "teatree"

    def test_runs_a_tool_as_themselves_and_leaves_an_audit_row(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", short_description="read over https")

        response = self.post(
            _rpc("tools/call", {"name": "ticket_get", "arguments": {"ticket": str(ticket.pk)}}), _assertion()
        )

        result = _result(response)
        assert not result.get("isError"), result
        assert json.loads(result["content"][0]["text"])["id"] == ticket.pk
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.caller_source, row.tool, row.outcome) == (
            "gitlab:amy",
            "iap",
            "ticket_get",
            McpCallAudit.Outcome.OK,
        )
        assert json.loads(row.arguments) == {"ticket": str(ticket.pk)}

    def test_a_colleague_refused_an_admin_tool_leaves_a_refused_row(self) -> None:
        response = self.post(
            _rpc("tools/call", {"name": "question_list", "arguments": {}}), _assertion(_COLLEAGUE_EMAIL)
        )

        result = _result(response)
        assert result["isError"] is True
        assert result["content"][0]["text"] == "question_list refused: only an admin may use it."
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.outcome, row.detail) == (
            "gitlab:bo",
            McpCallAudit.Outcome.REFUSED,
            "question_list refused: only an admin may use it.",
        )

    def test_the_audit_row_keeps_no_credential_from_the_arguments(self) -> None:
        credential = "glpat-" + "a1B2c3D4e5F6g7H8i9J0"

        self.post(
            _rpc("tools/call", {"name": "ticket_search", "arguments": {"text": f"token {credential}"}}),
            _assertion(),
        )

        row = McpCallAudit.objects.get()
        assert credential not in row.arguments
        assert row.tool == "ticket_search"


class TestTheMailboxOverTheNetwork(_HttpCase):
    def test_is_absent_and_the_instructions_say_so_even_with_a_mailbox_in_the_environment(self) -> None:
        with patch.dict("os.environ", _MAILBOX_ENV):
            initialized = self.post(_INITIALIZE, _assertion())
            listed = self.post(_rpc("tools/list", {}), _assertion())

        instructions = _result(initialized)["instructions"]
        assert "no live agent mailbox" in instructions
        assert "Live agent mailbox" not in instructions
        assert not {tool["name"] for tool in _result(listed)["tools"] if tool["name"].startswith("agent_mailbox_")}


class _ForgeOverlay(_Overlay):
    config = OverlayConfig(required_third_party_services=frozenset({Service.GITLAB, Service.NOTION}))


class TestAWriteOverTheNetwork(_HttpCase):
    def setUp(self) -> None:
        super().setUp()
        overlays = patch("teatree.mcp.server.get_all_overlays", return_value={"a": _ForgeOverlay()})
        overlays.start()
        self.addCleanup(overlays.stop)

    def call(self, tool: str, arguments: dict[str, Any], email: str = _ADMIN_EMAIL) -> dict[str, Any]:
        return _result(self.post(_rpc("tools/call", {"name": tool, "arguments": arguments}), _assertion(email)))

    def note(self, owner: str) -> dict[str, Any]:
        issue_url = "https://gitlab.com/acme/widgets/-/issues/7"
        ticket = TicketFactory(overlay="t3-teatree", requested_by=owner, issue_url=issue_url)
        arguments = {"issue_url": ticket.issue_url, "purpose": "requirement", "body": "One more case."}
        outcome = SimpleNamespace(
            issue_url=ticket.issue_url, kind="appended", purpose=SimpleNamespace(value="requirement")
        )
        with (
            patch("teatree.mcp.services_forge._forge_client"),
            patch("teatree.core.issue_hygiene.record_issue_note", return_value=outcome) as write,
        ):
            result = self.call("gitlab_issue_note", arguments, _COLLEAGUE_EMAIL)
        self.written = write.call_count
        return result

    def audit_row(self) -> tuple[str, str, str]:
        row = McpCallAudit.objects.get()
        return row.caller_key, row.tool, row.outcome

    def test_a_colleague_writes_on_their_own_ticket_and_the_call_is_recorded_as_theirs(self) -> None:
        result = self.note("gitlab:bo")

        assert not result.get("isError"), result
        assert self.written == 1
        assert self.audit_row() == ("gitlab:bo", "gitlab_issue_note", McpCallAudit.Outcome.OK)

    def test_the_send_audit_of_the_write_names_the_signed_in_colleague(self) -> None:
        issue_url = "https://gitlab.com/acme/widgets/-/issues/7"
        TicketFactory(overlay="t3-teatree", requested_by="gitlab:bo", issue_url=issue_url)

        def post_through_the_proxy(**_: object) -> SimpleNamespace:
            route_send(
                SendRequest(
                    channel=channel_for_forge("gitlab"),
                    destination="gitlab:acme/widgets",
                    payload="One more case.",
                    action="issue_note_status",
                    target=issue_url,
                )
            )
            return SimpleNamespace(issue_url=issue_url, kind="commented", purpose=SimpleNamespace(value="status"))

        with (
            patch("teatree.mcp.services_forge._forge_client"),
            patch("teatree.core.issue_hygiene.record_issue_note", side_effect=post_through_the_proxy),
        ):
            result = self.call(
                "gitlab_issue_note",
                {"issue_url": issue_url, "purpose": "status", "body": "One more case."},
                _COLLEAGUE_EMAIL,
            )

        assert not result.get("isError"), result
        assert SendAudit.objects.get().authorized_by == "gitlab:bo"

    def test_a_colleague_is_refused_a_write_on_somebody_elses_ticket(self) -> None:
        result = self.note("gitlab:amy")

        assert result["isError"] is True
        assert self.written == 0
        assert self.audit_row() == ("gitlab:bo", "gitlab_issue_note", McpCallAudit.Outcome.REFUSED)

    def test_every_write_the_server_registers_leaves_one_row_naming_the_signed_in_person(self) -> None:
        writes = sorted(
            tool.name
            for tool in async_to_sync(build_server(over_network=True).list_tools)()
            if not tool.annotations.read_only_hint
        )
        for email, key in ((_COLLEAGUE_EMAIL, "gitlab:bo"), (_ADMIN_EMAIL, "gitlab:amy")):
            for tool in writes:
                with self.subTest(tool=tool, caller=key):
                    McpCallAudit.objects.all().delete()

                    self.call(tool, {}, email)

                    assert McpCallAudit.objects.get().caller_key == key

    def test_merging_is_for_an_admin_alone(self) -> None:
        refused = self.call("pr_merge", {"clear_id": 999999}, _COLLEAGUE_EMAIL)
        refused_row = self.audit_row()
        McpCallAudit.objects.all().delete()
        merged = self.call("pr_merge", {"clear_id": 999999})

        assert refused["content"][0]["text"] == "pr_merge refused: only an admin may use it."
        assert refused_row == ("gitlab:bo", "pr_merge", McpCallAudit.Outcome.REFUSED)
        assert not merged.get("isError"), merged
        assert "not found" in json.loads(merged["content"][0]["text"])["error"]
        assert self.audit_row() == ("gitlab:amy", "pr_merge", McpCallAudit.Outcome.OK)

    def test_a_write_once_kept_on_the_factory_runs_for_an_admin_and_never_for_a_colleague(self) -> None:
        task = TaskFactory(ticket=TicketFactory(overlay="t3-teatree", requested_by="gitlab:bo"))
        arguments = {"task_id": task.pk}

        refused = self.call("task_complete", arguments, _COLLEAGUE_EMAIL)
        refused_row = self.audit_row()
        task.refresh_from_db()
        still_pending = task.status == Task.Status.PENDING
        McpCallAudit.objects.all().delete()
        completed = self.call("task_complete", arguments)

        assert refused["content"][0]["text"] == "task_complete refused: only an admin may use it."
        assert refused_row == ("gitlab:bo", "task_complete", McpCallAudit.Outcome.REFUSED)
        assert still_pending
        assert not completed.get("isError"), completed
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert self.audit_row() == ("gitlab:amy", "task_complete", McpCallAudit.Outcome.OK)


class TestTheReadOnlyNetworkServer(_HttpCase):
    read_only = True

    def test_lists_only_read_tools_and_no_mailbox(self) -> None:
        listed = _result(self.post(_rpc("tools/list", {}), _assertion()))["tools"]
        names = {tool["name"] for tool in listed}

        assert "ticket_get" in names
        assert all(tool["annotations"]["readOnlyHint"] for tool in listed)
        assert names.isdisjoint({"pr_merge", "pr_create", "ticket_start", "task_create", "config_setting_set"})
        assert not {name for name in names if name.startswith("agent_mailbox_")}
        assert "no live agent mailbox" in _result(self.post(_INITIALIZE, _assertion()))["instructions"]

    def test_an_admin_write_is_not_run_as_the_factory(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree")

        result = _result(
            self.post(_rpc("tools/call", {"name": "pr_create", "arguments": {"ticket": str(ticket.pk)}}), _assertion())
        )

        assert result["isError"] is True
        assert "pr_create" in result["content"][0]["text"]
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.tool, row.outcome) == ("gitlab:amy", "pr_create", McpCallAudit.Outcome.FAILED)


class TestARequestThatIsNotAProvenPerson(_HttpCase):
    def test_is_refused_before_initialize_and_reaches_no_tool(self) -> None:
        cases = {
            "no header": (None, 401),
            "wrong audience": (_assertion(audience="/projects/1/global/backendServices/2"), 401),
            "expired": (_assertion(expires_in=-60), 401),
            "unsigned": (_unsigned(), 401),
            "signed by another key": (_assertion(key=_OTHER_KEY), 401),
            "another domain": (_assertion("stranger@gmail.com"), 403),
        }
        for case, (assertion, status) in cases.items():
            with self.subTest(case=case):
                initialized = self.post(_INITIALIZE, assertion)
                called = self.post(_rpc("tools/call", {"name": "ticket_list", "arguments": {}}), assertion)

                assert (initialized.status_code, called.status_code) == (status, status)
                assert "result" not in initialized.text
        assert not McpCallAudit.objects.exists()


class TestTheRegistrySaysWhoIsAnAdminByDefault(_HttpCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.clear("mcp_every_caller_is_admin")
        ConfigSetting.objects.set_value("self_signup_email_domain", "example.com")

    def test_an_admin_tool_runs_for_the_admin_and_is_refused_to_everybody_else_who_signs_in(self) -> None:
        call = _rpc("tools/call", {"name": "question_list", "arguments": {}})
        people = {
            "gitlab:amy": (_assertion(_ADMIN_EMAIL), McpCallAudit.Outcome.OK),
            "gitlab:bo": (_assertion(_COLLEAGUE_EMAIL), McpCallAudit.Outcome.REFUSED),
            "google:new@example.com": (_signed_up(), McpCallAudit.Outcome.REFUSED),
        }
        for assertion, _outcome in people.values():
            self.post(call, assertion)

        assert dict(McpCallAudit.objects.values_list("caller_key", "outcome")) == {
            key: outcome for key, (_assertion_of, outcome) in people.items()
        }


class TestEverySignedInPersonIsAnAdminWhileTheSettingIsOn(_HttpCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=True)
        ConfigSetting.objects.set_value("self_signup_email_domain", "example.com")

    def test_an_invited_colleague_runs_an_admin_tool(self) -> None:
        response = self.post(
            _rpc("tools/call", {"name": "question_list", "arguments": {}}), _assertion(_COLLEAGUE_EMAIL)
        )

        assert not _result(response).get("isError"), response.text
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.tool, row.outcome) == ("gitlab:bo", "question_list", McpCallAudit.Outcome.OK)

    def test_a_person_who_signed_themselves_up_runs_an_admin_tool(self) -> None:
        response = self.post(_rpc("tools/call", {"name": "question_list", "arguments": {}}), _signed_up())

        assert not _result(response).get("isError"), response.text
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.outcome) == ("google:new@example.com", McpCallAudit.Outcome.OK)

    def test_another_domain_is_still_refused_before_initialize(self) -> None:
        assert self.post(_INITIALIZE, _assertion("stranger@gmail.com")).status_code == 403

    def test_a_person_the_registry_no_longer_serves_is_refused_and_reaches_no_tool(self) -> None:
        _person("cy", "cy@example.com")

        called = self.post(_rpc("tools/call", {"name": "question_list", "arguments": {}}), _assertion("cy@example.com"))

        assert called.status_code == 403, called.text
        assert not McpCallAudit.objects.exists()


class TestSelfSignUpIsOffByDefault(_HttpCase):
    def test_an_account_nobody_registered_is_refused_and_registers_nothing(self) -> None:
        response = self.post(_INITIALIZE, _signed_up())

        assert response.status_code == 403, response.text
        assert not OperatorIdentity.objects.filter(platform="google", handle="new@example.com").exists()


class TestSelfSignUp(_HttpCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("self_signup_email_domain", "example.com")

    def google_rows(self, email: str) -> int:
        return OperatorIdentity.objects.filter(platform="google", handle=email).count()

    def test_the_first_request_of_a_company_account_registers_a_colleague_and_is_answered(self) -> None:
        email = "New.Person@Example.com"

        initialized = self.post(_INITIALIZE, _signed_up(email))

        assert initialized.status_code == 200, initialized.text
        person = OperatorIdentity.objects.get(platform="google", handle="new.person@example.com").user
        assert (person.is_active, person.is_staff, person.is_superuser) == (True, False, False)
        assert not person.has_usable_password()
        assert not person.operator_identities.exclude(platform="google").exists()

    def test_the_new_person_reads_as_a_colleague_and_writes_on_no_ticket_they_did_not_ask_for(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", requested_by="gitlab:bo")

        read = self.post(
            _rpc("tools/call", {"name": "ticket_get", "arguments": {"ticket": str(ticket.pk)}}),
            _signed_up(),
        )
        write = self.post(
            _rpc("tools/call", {"name": "pr_create", "arguments": {"ticket": str(ticket.pk)}}),
            _signed_up(),
        )

        assert not _result(read).get("isError"), read.text
        assert _result(write)["isError"] is True
        assert _result(write)["content"][0]["text"] == f"pr_create refused: ticket {ticket.pk} is not yours."
        rows = list(McpCallAudit.objects.order_by("pk").values_list("caller_key", "tool", "outcome"))
        assert rows == [
            ("google:new@example.com", "ticket_get", McpCallAudit.Outcome.OK),
            ("google:new@example.com", "pr_create", McpCallAudit.Outcome.REFUSED),
        ]

    def test_a_second_request_reuses_the_person(self) -> None:
        users = get_user_model().objects.count()

        self.post(_INITIALIZE, _signed_up())
        self.post(_rpc("tools/list", {}), _signed_up())

        assert self.google_rows("new@example.com") == 1
        assert get_user_model().objects.count() == users + 1

    def test_an_account_outside_the_company_domain_is_refused_and_registers_nothing(self) -> None:
        for email in ("eve@gmail.com", "eve@example.com.evil.org", "eve@sub.example.com", "eve@exampleorg.co"):
            with self.subTest(email):
                users = get_user_model().objects.count()

                response = self.post(_INITIALIZE, _signed_up(email))

                assert response.status_code == 403
                assert self.google_rows(email) == 0
                assert get_user_model().objects.count() == users

    def test_a_username_somebody_else_holds_registers_nobody_and_leaves_that_user_alone(self) -> None:
        holder = get_user_model().objects.create_user(username="google-new@example.com")

        response = self.post(_INITIALIZE, _signed_up())

        assert response.status_code == 403
        assert self.google_rows("new@example.com") == 0
        assert not holder.operator_identities.exists()

    def test_a_plain_identity_header_names_nobody(self) -> None:
        headers = {**_ACCEPT, "x-goog-authenticated-user-email": "accounts.google.com:new@example.com"}

        response = self.exchange(("POST", MCP_PATH, _INITIALIZE, headers))[0]

        assert response.status_code == 401
        assert self.google_rows("new@example.com") == 0

    def test_a_person_an_admin_deactivated_stays_refused_and_is_not_registered_again(self) -> None:
        self.post(_INITIALIZE, _signed_up())
        get_user_model().objects.filter(operator_identities__handle="new@example.com").update(is_active=False)
        users = get_user_model().objects.count()

        response = self.post(_INITIALIZE, _signed_up())

        assert response.status_code == 403
        assert self.google_rows("new@example.com") == 1
        assert get_user_model().objects.count() == users

    def test_an_address_an_admin_removed_stays_refused_and_is_not_registered_again(self) -> None:
        self.post(_INITIALIZE, _signed_up())
        OperatorIdentity.objects.filter(platform="google", handle="new@example.com").delete()

        response = self.post(_INITIALIZE, _signed_up())

        assert response.status_code == 403
        kept = OperatorIdentity.objects.get(platform="google", handle="new@example.com")
        assert kept.user.is_active is False

    def test_the_address_of_a_user_an_admin_deleted_stays_refused(self) -> None:
        self.post(_INITIALIZE, _signed_up())
        get_user_model().objects.filter(operator_identities__handle="new@example.com").delete()

        response = self.post(_INITIALIZE, _signed_up())

        assert response.status_code == 403
        assert self.google_rows("new@example.com") == 1

    def test_a_company_address_without_the_hosted_domain_claim_is_refused(self) -> None:
        response = self.post(_INITIALIZE, _assertion("new@example.com"))

        assert response.status_code == 403
        assert self.google_rows("new@example.com") == 0

    def test_a_hosted_domain_claim_of_another_domain_is_refused(self) -> None:
        response = self.post(_INITIALIZE, _assertion("new@example.com", extra={"hd": "example.org"}))

        assert response.status_code == 403
        assert self.google_rows("new@example.com") == 0

    def test_an_email_marked_unverified_is_refused_and_one_marked_verified_is_registered(self) -> None:
        refused = self.post(_INITIALIZE, _signed_up("unverified@example.com", email_verified=False))
        accepted = self.post(_INITIALIZE, _signed_up("verified@example.com", email_verified=True))

        assert (refused.status_code, accepted.status_code) == (403, 200)
        assert self.google_rows("unverified@example.com") == 0
        assert self.google_rows("verified@example.com") == 1

    def test_an_empty_domain_setting_turns_self_sign_up_off(self) -> None:
        ConfigSetting.objects.set_value("self_signup_email_domain", "")

        response = self.post(_INITIALIZE, _signed_up())

        assert response.status_code == 403
        assert self.google_rows("new@example.com") == 0

    def test_the_domain_comes_from_the_setting(self) -> None:
        ConfigSetting.objects.set_value("self_signup_email_domain", "example.org")

        accepted = self.post(_INITIALIZE, _signed_up("new@example.org"))
        refused = self.post(_INITIALIZE, _signed_up())

        assert (accepted.status_code, refused.status_code) == (200, 403)


class TestAnAnswerOverTheNetwork(_HttpCase):
    def question_of(
        self, requested_by: str | None, audience: str = DeferredQuestion.Audience.INTERNAL
    ) -> DeferredQuestion:
        task = None if requested_by is None else TaskFactory(ticket=TicketFactory(requested_by=requested_by))
        return DeferredQuestion.objects.create(question="which way?", audience=audience, parked_task=task)

    def answer(self, question: DeferredQuestion, email: str, **sent: str) -> dict[str, Any]:
        arguments = {"question_id": question.pk, "text": "left", **sent}
        call = _rpc("tools/call", {"name": "question_answer", "arguments": arguments})
        return _result(self.post(call, _assertion(email)))

    def recorded(self, question: DeferredQuestion) -> tuple[str, str, str]:
        audit = DeferredQuestionAudit.objects.get(question=question, action="answered")
        return audit.person, audit.resolver_id, McpCallAudit.objects.get().caller_key

    def test_a_colleague_answers_a_question_of_their_own_ticket_and_is_the_recorded_answerer(self) -> None:
        question = self.question_of("gitlab:bo")

        result = self.answer(question, _COLLEAGUE_EMAIL, resolver="slack:U0SOMEONEELSE")

        assert not result.get("isError"), result
        question.refresh_from_db()
        assert question.answer_text == "left"
        assert self.recorded(question) == ("gitlab:bo", "gitlab:bo", "gitlab:bo")

    def test_a_ticket_they_started_from_slack_is_theirs_and_the_answer_is_recorded_under_their_forge_key(self) -> None:
        _in_slack("bo", "U0BO")
        question = self.question_of("slack:U0BO")

        result = self.answer(question, _COLLEAGUE_EMAIL)

        assert not result.get("isError"), result
        assert self.recorded(question) == ("gitlab:bo", "gitlab:bo", "gitlab:bo")

    def test_a_question_of_another_persons_ticket_stays_closed_to_a_colleague(self) -> None:
        cases = {
            "an admin's ticket": "gitlab:amy",
            "a ticket nobody requested": "",
            "a question no ticket owns": None,
            "a registered person's chat ticket": "slack:U0AMY",
            "an unregistered requester": "slack:U0NOBODY",
        }
        _in_slack("amy", "U0AMY")
        for case, requester in cases.items():
            with self.subTest(case):
                McpCallAudit.objects.all().delete()
                question = self.question_of(requester)

                result = self.answer(question, _COLLEAGUE_EMAIL)

                assert result["isError"] is True
                assert result["content"][0]["text"] == f"question_answer refused: question {question.pk} is not yours."
                question.refresh_from_db()
                assert question.is_pending
                assert not DeferredQuestionAudit.objects.filter(question=question).exists()
                row = McpCallAudit.objects.get()
                assert (row.caller_key, row.tool, row.outcome) == (
                    "gitlab:bo",
                    "question_answer",
                    McpCallAudit.Outcome.REFUSED,
                )

    def test_an_admin_answers_any_question_and_is_the_recorded_answerer(self) -> None:
        question = self.question_of("gitlab:bo")

        result = self.answer(question, _ADMIN_EMAIL)

        assert not result.get("isError"), result
        assert self.recorded(question) == ("gitlab:amy", "gitlab:amy", "gitlab:amy")

    def test_an_unregistered_sign_in_is_refused_at_the_door_and_answers_nothing(self) -> None:
        question = self.question_of("gitlab:bo")

        response = self.post(
            _rpc("tools/call", {"name": "question_answer", "arguments": {"question_id": question.pk, "text": "left"}}),
            _assertion("stranger@gmail.com"),
        )

        assert response.status_code == 403
        question.refresh_from_db()
        assert question.is_pending
        assert not DeferredQuestionAudit.objects.exists()
        assert not McpCallAudit.objects.exists()

    def card_answered_through(self, card: DeferredQuestion, email: str) -> dict[str, Any]:
        backend = MagicMock()
        backend.update_message.return_value = {"ok": True}
        with patch.object(notify_module, "resolve_owner_dm_backend", return_value=(backend, None)):
            return self.answer(card, email)

    def test_a_colleague_answers_the_owner_card_of_their_own_ticket_as_the_owner_s_own_session_does(self) -> None:
        card = self.question_of("gitlab:bo", DeferredQuestion.Audience.ADMIN_QUESTION)

        result = self.card_answered_through(card, _COLLEAGUE_EMAIL)

        assert json.loads(result["content"][0]["text"])["ok"] is True
        card.refresh_from_db()
        assert (card.answer_text, card.resolved_via) == ("left", DeferredQuestion.ResolvedVia.PERSON)
        assert not card.answered_on_owner_channel
        assert not card.answered_by_an_admin
        assert self.recorded(card) == ("gitlab:bo", "person:gitlab:bo", "gitlab:bo")

    def test_an_admin_answers_a_card_raised_for_the_whole_factory_and_a_colleague_does_not(self) -> None:
        card = self.question_of("gitlab:bo", DeferredQuestion.Audience.ADMIN_QUESTION)
        DeferredQuestion.objects.filter(pk=card.pk).update(dedupe_marker="architecture:pick-a-store")

        refused = self.card_answered_through(card, _COLLEAGUE_EMAIL)
        assert refused["isError"] is True
        card.refresh_from_db()
        assert card.is_pending
        McpCallAudit.objects.all().delete()

        answered = self.card_answered_through(card, _ADMIN_EMAIL)

        assert json.loads(answered["content"][0]["text"])["ok"] is True
        card.refresh_from_db()
        assert card.resolved_via == DeferredQuestion.ResolvedVia.OPERATOR
        assert self.recorded(card) == ("gitlab:amy", "operator:gitlab:amy", "gitlab:amy")

    def test_a_run_of_the_factory_never_answers_an_owner_card_here(self) -> None:
        card = self.question_of("gitlab:bo", DeferredQuestion.Audience.ADMIN_QUESTION)
        run_scope = RunOwn(7, card.parked_task.ticket.pk)

        with acting_as(Caller("task:7", AskerLevel.UNKNOWN, CallerKind.RUN, "slot", run_scope)):
            result = async_to_sync(build_server().call_tool)(
                "question_answer", {"question_id": card.pk, "text": "left"}
            )

        assert json.loads(result.content[0].text)["ok"] is False
        card.refresh_from_db()
        assert card.is_pending


class TestTheHealthEndpoint(_HttpCase):
    def test_answers_the_probe_without_a_sign_in(self) -> None:
        response = self.exchange(("GET", HEALTH_PATH, None, {}))[0]

        assert (response.status_code, response.text) == (200, "ok")


@pytest.mark.parametrize("audience", ["", "factory", "/projects/x/global/backendServices/1"])
def test_the_verifier_refuses_to_start_without_an_iap_backend_audience(audience: str) -> None:
    with pytest.raises(ValueError, match="backendServices"):
        IapVerifier.for_audience(audience)
