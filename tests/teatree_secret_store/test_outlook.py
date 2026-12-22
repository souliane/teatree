"""Mail and calendar reads of a person's own mailbox: only Microsoft is stubbed, at the HTTP transport.

The store routing, the registered person, the command and the MCP registration run for real, so what is
pinned is what a caller sees: the rows, the exit code of each failure, whose connection signed in, and that
no request other than a GET reaches Graph.
"""

import json
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, quote

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.models import ConfigSetting
from teatree.mcp.access import Caller, acting_as
from teatree.mcp.server import build_server
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.operator import OperatorRole
from teatree.outlook import outlook
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import MICROSOFT_USER_TOKENS, user_secret_id
from teatree.secret_writer.client import PutResult, SecretWriterClient
from teatree.user_secrets import personal_access, personal_mailbox

pytestmark = pytest.mark.usefixtures("factory_scene")

MAILBOX = "amy@shop.invalid"
AMY = "refresh-amy-1"
BOB = "refresh-bob-1"
_ENTRIES = {"tenant_id": "tenant-1", "client_id": "client-1", "client_secret": "s3cret-value"}


def _mail(number: int, *, draft: bool = False) -> dict[str, Any]:
    return {
        "id": f"id-{number}",
        "internetMessageId": f"<m{number}@shop.invalid>",
        "conversationId": "conv-1",
        "subject": f"Offer {number}",
        "from": {"emailAddress": {"name": "Contact", "address": "contact@shop.invalid"}},
        "toRecipients": [{"emailAddress": {"name": MAILBOX, "address": MAILBOX}}],
        "ccRecipients": [],
        "receivedDateTime": f"2026-11-{number:02d}T08:00:00Z",
        "sentDateTime": f"2026-11-{number:02d}T07:59:00Z",
        "hasAttachments": False,
        "isDraft": draft,
        "bodyPreview": "see attached",
        "webLink": f"https://outlook.invalid/{number}",
    }


def _occurrence(subject: str, day: int) -> dict[str, Any]:
    return {
        "id": f"event-{day}",
        "subject": subject,
        "start": {"dateTime": f"2026-11-{day:02d}T09:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": f"2026-11-{day:02d}T09:30:00.0000000", "timeZone": "UTC"},
        "organizer": {"emailAddress": {"name": "Owner", "address": MAILBOX}},
        "attendees": [{"emailAddress": {"name": "Clerk", "address": "clerk@office.invalid"}}],
        "isCancelled": False,
        "location": {"displayName": "Teams"},
        "webLink": f"https://outlook.invalid/event-{day}",
    }


class FakeMicrosoft:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.pages: dict[str, list[list[dict[str, Any]]]] = {"messages": [[_mail(2), _mail(1)]], "calendarView": [[]]}
        self.items: dict[str, dict[str, Any]] = {}
        self.sign_in_status = 200
        self.rotates_to = ""
        self.graph_failure: tuple[int, str] | None = None
        self.reachable = True

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._answer))

    @property
    def graph_requests(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.host == "graph.microsoft.com"]

    @property
    def redeemed(self) -> list[str]:
        sign_ins = [request for request in self.requests if request.url.host == "login.microsoftonline.com"]
        return [parse_qs(request.content.decode())["refresh_token"][0] for request in sign_ins]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if not self.reachable:
            unreachable = "no route"
            raise httpx.ConnectError(unreachable, request=request)
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            rotated = {"refresh_token": self.rotates_to} if self.rotates_to else {}
            return httpx.Response(self.sign_in_status, json={"access_token": "bearer-1", **rotated})
        if self.graph_failure:
            status, code = self.graph_failure
            return httpx.Response(status, json={"error": {"code": code, "message": "refused"}})
        collection = request.url.raw_path.split(b"?")[0].decode().rsplit("/", 1)[-1]
        if collection in self.items:
            return httpx.Response(200, json=self.items[collection])
        if collection not in self.pages:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound", "message": "not found"}})
        pages = self.pages[collection]
        index = int(request.url.params.get("page", "0"))
        following = {"@odata.nextLink": str(request.url.copy_set_param("page", str(index + 1)))}
        return httpx.Response(200, json={"value": pages[index], **(following if index + 1 < len(pages) else {})})


class OutlookCase(TestCase):
    @pytest.fixture(autouse=True)
    def _microsoft(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.microsoft = FakeMicrosoft()
        self.stored: dict[str, str] = {}
        monkeypatch.setattr(outlook, "http_client", self.microsoft.client)
        monkeypatch.setattr(pass_store, "pass_or_default", lambda entry, default="": self.stored.get(entry, default))

    def register(self, *, without: str = "") -> None:
        for name, value in _ENTRIES.items():
            if name != without:
                ConfigSetting.objects.set_value(f"outlook_{name}_pass_key", f"venue/outlook-{name}", scope="t3-teatree")
                self.stored[f"venue/outlook-{name}"] = value
        self.person("amy", connection=AMY, admin=True)
        self.person("bob", connection=BOB, admin=True)

    def person(self, handle: str, *, connection: str = "", admin: bool = False) -> Operator:
        operator = Operator.objects.create(
            gitlab_handle=handle,
            slack_id=f"U0{handle.upper()}",
            role=OperatorRole.ADMIN if admin else OperatorRole.COLLABORATOR,
        )
        invite(handle)
        if connection:
            self.stored[MICROSOFT_USER_TOKENS.instance(handle)] = connection
            UserSecret.objects.create(
                operator=operator,
                kind="microsoft",
                container_id=user_secret_id("microsoft", handle),
                fingerprint="0" * 12,
            )
        return operator

    def run_command(self, *args: str, person: str = "amy") -> tuple[int, str, str]:
        out, err = StringIO(), StringIO()
        try:
            call_command("outlook", "--as", person, *args, stdout=out, stderr=err)
        except SystemExit as stop:
            return int(stop.code or 0), out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()


class TestMessages(OutlookCase):
    def test_mail_is_listed_newest_first_with_its_internet_message_id(self) -> None:
        self.register()

        code, out, _err = self.run_command("messages", "--since", "2026-11-01", "--json")

        listed = json.loads(out)
        assert code == 0
        assert [mail["internet_message_id"] for mail in listed] == ["<m2@shop.invalid>", "<m1@shop.invalid>"]
        assert listed[0]["from"] == "Contact <contact@shop.invalid>"
        assert listed[0]["to"] == [MAILBOX]
        asked = self.microsoft.graph_requests[0]
        assert asked.url.path == "/v1.0/me/messages"
        assert asked.url.params["$filter"] == "receivedDateTime ge 2026-11-01T00:00:00Z"
        assert asked.url.params["$orderby"] == "receivedDateTime desc"
        assert asked.headers["Authorization"] == "Bearer bearer-1"

    def test_a_search_carries_its_day_bounds_inside_the_query_because_graph_takes_no_filter_with_it(self) -> None:
        self.register()

        mails = personal_mailbox.open_for("gitlab:amy").messages(
            search='subject:"invoice"', since="2026-11-03T10:00:00+01:00"
        )

        params = self.microsoft.graph_requests[0].url.params
        assert params["$search"] == '"subject:\\"invoice\\" AND received>=2026-11-03"'
        assert "$filter" not in params
        assert "$orderby" not in params
        assert [mail["id"] for mail in mails] == ["id-2", "id-1"]

    def test_drafts_are_never_listed_and_paging_stops_at_the_limit(self) -> None:
        self.register()
        self.microsoft.pages["messages"] = [[_mail(9, draft=True), _mail(8)], [_mail(7), _mail(6)], [_mail(5)]]

        mails = personal_mailbox.open_for("gitlab:amy").messages(limit=2)

        assert [mail["id"] for mail in mails] == ["id-8", "id-7"]
        assert len(self.microsoft.graph_requests) == 2

    def test_one_mail_is_shown_with_its_body_as_text(self) -> None:
        self.register()
        self.microsoft.items["id-4"] = {**_mail(4), "body": {"contentType": "text", "content": "Dear all"}}

        code, out, _err = self.run_command("show", "id-4")

        assert code == 0
        assert out.rstrip().endswith("Dear all")
        assert self.microsoft.graph_requests[0].headers["Prefer"] == 'outlook.body-content-type="text"'

    def test_a_message_id_is_encoded_as_one_path_segment_of_the_request(self) -> None:
        self.register()
        awkward = "AAMk/../../calendar?x=1#top"
        self.microsoft.items[quote(awkward, safe="")] = {**_mail(4), "body": {"content": "Dear all"}}

        personal_mailbox.open_for("gitlab:amy").message(awkward)

        [asked] = self.microsoft.graph_requests
        assert asked.url.raw_path.split(b"?")[0] == f"/v1.0/me/messages/{quote(awkward, safe='')}".encode()
        assert asked.url.params["$select"].endswith(",body")

    def test_a_draft_is_not_shown(self) -> None:
        self.register()
        self.microsoft.items["id-4"] = {**_mail(4, draft=True), "body": {"content": "unsent"}}

        code, out, err = self.run_command("show", "id-4")

        assert (code, out) == (2, "")
        assert "draft" in err


class TestEvents(OutlookCase):
    def test_occurrences_in_the_window_match_the_subject_in_any_case(self) -> None:
        self.register()
        self.microsoft.pages["calendarView"] = [
            [_occurrence("Weekly Planning (Demo) Review", 18), _occurrence("Daily Standup", 19)],
            [_occurrence("weekly planning (demo) review", 25)],
        ]

        code, out, _err = self.run_command(
            "events", "--start", "2026-11-01", "--end", "2026-11-26", "--subject", "Weekly Planning (De", "--json"
        )

        events = json.loads(out)
        assert code == 0
        assert [(event["start"], event["end"]) for event in events] == [
            ("2026-11-18T09:00:00Z", "2026-11-18T09:30:00Z"),
            ("2026-11-25T09:00:00Z", "2026-11-25T09:30:00Z"),
        ]
        assert events[0]["attendees"] == ["Clerk <clerk@office.invalid>"]
        asked = self.microsoft.graph_requests[0]
        assert asked.url.path == "/v1.0/me/calendarView"
        assert (asked.url.params["startDateTime"], asked.url.params["endDateTime"]) == (
            "2026-11-01T00:00:00Z",
            "2026-11-26T00:00:00Z",
        )
        assert asked.headers["Prefer"] == 'outlook.timezone="UTC"'


class TestNothingIsWritten(OutlookCase):
    def test_every_request_that_reaches_graph_is_a_get(self) -> None:
        self.register()
        self.microsoft.items["id-4"] = {**_mail(4), "body": {"content": "x"}}
        mailbox = personal_mailbox.open_for("gitlab:amy")

        mailbox.messages(search="invoice")
        mailbox.messages(since="2026-11-01", until="2026-11-30")
        mailbox.message("id-4")
        mailbox.events(start="2026-11-01", end="2026-11-30")

        assert {request.method for request in self.microsoft.graph_requests} == {"GET"}
        sign_ins = [request for request in self.microsoft.requests if request.url.host != "graph.microsoft.com"]
        assert [(request.method, request.url.path) for request in sign_ins] == [("POST", "/tenant-1/oauth2/v2.0/token")]

    def test_no_other_overlay_module_names_graph_or_the_sign_in_host(self) -> None:
        overlay = Path(outlook.__file__).parent
        naming = sorted(
            path.name
            for path in overlay.rglob("*.py")
            if any(host in path.read_text(encoding="utf-8") for host in ("graph.microsoft.com", "microsoftonline"))
        )

        assert naming == ["outlook.py"]


class TestFailuresAreLoud(OutlookCase):
    def test_a_registration_missing_from_the_store_exits_3_naming_the_entry_and_asks_microsoft_nothing(self) -> None:
        self.register(without="client_secret")

        code, out, err = self.run_command("messages", "--json")

        assert (code, out) == (3, "")
        assert "outlook/client-secret" in err
        assert self.microsoft.requests == []

    def test_each_refusal_keeps_its_own_exit_code(self) -> None:
        self.register()
        codes = {}
        for status, reason in ((401, "InvalidAuthenticationToken"), (403, "ErrorAccessDenied"), (400, "BadRequest")):
            self.microsoft.graph_failure = (status, reason)
            codes[status], out, err = self.run_command("messages")
            assert out == ""
            assert reason in err
            assert _ENTRIES["client_secret"] not in err

        assert codes == {401: 5, 403: 7, 400: 8}

    def test_a_refused_sign_in_exits_5_without_quoting_the_secret(self) -> None:
        self.register()
        self.microsoft.sign_in_status = 401

        code, _out, err = self.run_command("events", "--start", "2026-11-01", "--end", "2026-11-02")

        assert code == 5
        assert _ENTRIES["client_secret"] not in err

    def test_a_date_that_is_no_iso_date_exits_8_before_any_request(self) -> None:
        self.register()

        code, _out, err = self.run_command("messages", "--since", "last tuesday")

        assert code == 8
        assert "last tuesday" in err
        assert self.microsoft.graph_requests == []

    def test_an_unreachable_microsoft_exits_6(self) -> None:
        self.register()
        self.microsoft.reachable = False

        assert self.run_command("messages")[0] == 6


class TestAPersonReadsOnlyTheirOwnMailbox(OutlookCase):
    def test_each_person_signs_in_with_their_own_connection_and_never_the_other_s(self) -> None:
        self.register()

        self.run_command("messages", person="amy")
        self.run_command("messages", person="bob")

        assert self.microsoft.redeemed == [AMY, BOB]

    def test_a_person_who_never_connected_and_one_nobody_registered_exit_3_and_microsoft_is_asked_nothing(self) -> None:
        self.register()
        self.person("dana", admin=True)

        for person, expected in (
            ("dana", "dana has no Microsoft connection"),
            ("stranger", "stranger is not an active admin"),
            ("carol", "carol is not an active admin"),
        ):
            code, out, err = self.run_command("messages", person=person)

            assert (code, out) == (3, "")
            assert expected in err
        assert personal_access.setup_link() in self.run_command("messages", person="dana")[2]
        assert self.microsoft.requests == []

    def test_a_person_who_disconnected_reads_nothing_more(self) -> None:
        self.register()
        UserSecret.objects.get(operator__gitlab_handle="amy").remove()

        code, _out, err = self.run_command("messages")

        assert code == 3
        assert "amy has no Microsoft connection" in err
        assert self.microsoft.requests == []

    def test_a_refresh_token_microsoft_rotates_is_kept_for_the_next_read(self) -> None:
        self.register()
        self.microsoft.rotates_to = "refresh-amy-2"

        with patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "2")) as stored:
            self.run_command("messages")

        assert stored.call_args.args == ("microsoft", "amy", None, "refresh-amy-2")
        assert UserSecret.objects.get(operator__gitlab_handle="amy").state == UserSecret.State.ACTIVE

    def test_a_refresh_token_that_arrives_after_the_person_disconnected_is_dropped_and_brings_nothing_back(
        self,
    ) -> None:
        self.register()
        self.microsoft.rotates_to = "refresh-amy-2"
        original = outlook.Mailbox._bearer

        def disconnect_then_sign_in(mailbox: outlook.Mailbox) -> str:
            with patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "9")):
                UserSecret.objects.get(operator__gitlab_handle="amy").remove()
            return original(mailbox)

        with (
            patch.object(outlook.Mailbox, "_bearer", disconnect_then_sign_in),
            patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "2")) as stored,
        ):
            self.run_command("messages")

        assert stored.call_count == 0
        assert UserSecret.objects.get(operator__gitlab_handle="amy").state == UserSecret.State.REMOVED

    def test_a_connection_microsoft_revoked_exits_5_and_says_to_connect_again(self) -> None:
        self.register()
        self.microsoft.sign_in_status = 400

        code, _out, err = self.run_command("messages")

        assert code == 5
        assert "revoked or expired" in err


class TestMcpTools(OutlookCase):
    def call(self, tool: str, *, caller: str = "gitlab:amy", **arguments: Any) -> Any:
        with acting_as(Caller.person(caller, "test")):
            result = async_to_sync(build_server().call_tool)(tool, arguments)
        return result.structured_content["result"]

    def test_the_three_reads_are_served_read_only_to_any_registered_person(self) -> None:
        tools = {tool.name: tool for tool in async_to_sync(build_server().list_tools)()}

        assert {"outlook_messages", "outlook_message", "outlook_events"} <= set(tools)
        assert all(tools[name].annotations.read_only_hint for name in tools if name.startswith("outlook_"))

    def test_the_tool_reads_the_signed_in_person_s_own_mail_and_the_command_answers_the_same(self) -> None:
        self.register()

        served = self.call("outlook_messages", since="2026-11-01", caller="gitlab:bob")

        assert served == json.loads(self.run_command("messages", "--since", "2026-11-01", "--json", person="bob")[1])
        assert set(self.microsoft.redeemed) == {BOB}

    def test_a_missing_registration_reaches_the_caller_as_exit_3_and_never_as_no_mail(self) -> None:
        self.person("amy", connection=AMY, admin=True)

        with pytest.raises(ToolError) as refused:
            self.call("outlook_events", start="2026-11-01", end="2026-11-02")

        assert "outlook exit 3 (no Outlook credential is configured on this host)" in str(refused.value)

    def test_a_person_with_no_connection_is_told_to_connect_and_never_given_an_empty_list(self) -> None:
        self.register()
        self.person("carol")

        with pytest.raises(ToolError) as refused:
            self.call("outlook_messages", caller="gitlab:carol")

        assert "carol has no Microsoft connection" in str(refused.value)
        assert self.microsoft.requests == []
