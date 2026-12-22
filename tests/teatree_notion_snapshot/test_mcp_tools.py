"""The Notion capture/diff capability as tools on the teatree MCP server.

Only Notion itself is stubbed: the capture history on disk, the block diff and
the server registration all run for real. What these tools are worth is what
they refuse to answer — a window with no baseline has to reach the agent as an
error, never as an empty diff that reads as "nothing changed" — so the refusals
are exercised through the same ``call_tool`` path an agent uses.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import DatabaseError
from django.test import TestCase
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ToolAnnotations

from teatree.backends.notion.errors import NotionTokenMissingError
from teatree.backends.notion.liveness import Liveness, LivenessVerdict
from teatree.backends.types import Service
from teatree.core.models import ConfigSetting, OperatorIdentity, Ticket
from teatree.mcp.access import OWN_ACCOUNT_WRITE, Caller, CallerKind, ToolClass, acting_as, role_of
from teatree.mcp.server import build_server
from teatree.notion_snapshot.store import PendingCapture, SnapshotStore
from teatree.ops.models.operator import Operator
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import AskSource
from teatree.owner_asks.owner_ask_pointer import fingerprint_of
from teatree.seam_default import mcp_tools
from teatree.types import AskerLevel
from tests._owner_ask_kit import asks, filed_ask, register_owner

pytestmark = pytest.mark.usefixtures("factory_scene")

ROOT = "2222cafe-2222-8222-8afe-2222cafe2222"
MONDAY = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
TUESDAY_SPEC = "2026-08-11T09:00+00:00"
WEDNESDAY = datetime(2026, 8, 12, 9, 0, tzinfo=UTC)

BEFORE = "## Scope\n\nThe price is held for 2 hours after checkout.\n"
AFTER = "## Scope\n\nThe price is held for 5 hours after checkout.\n"

type RawBlock = dict[str, Any]


def _rich(text: str) -> list[RawBlock]:
    return [{"plain_text": text, "annotations": {}}]


class FakeNotion:
    """The three reads a capture makes, served from an in-memory page."""

    def __init__(self, title: str, blocks: list[RawBlock]) -> None:
        self.title = title
        self.blocks = blocks

    def get_page(self, page_id: str) -> RawBlock:
        return {
            "url": f"https://app.notion.com/p/{page_id}",
            "properties": {"Name": {"type": "title", "title": _rich(self.title)}},
        }

    def list_block_children(self, block_id: str) -> list[RawBlock]:
        return self.blocks if block_id == ROOT else []

    def page_liveness(self, page_id: str) -> LivenessVerdict:
        del page_id
        return LivenessVerdict(state=Liveness.LIVE, reason="not archived", detail="live in its database")


@pytest.fixture
def store_root(tmp_path: Path) -> Path:
    return tmp_path / "data" / "notion-snapshots"


@pytest.fixture(autouse=True)
def _store_location(store_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(store_root.parent))


@pytest.fixture
def notion() -> FakeNotion:
    return FakeNotion(
        "Price handling",
        [
            {"id": "h1", "type": "heading_2", "heading_2": {"rich_text": _rich("Scope")}, "has_children": False},
            {
                "id": "p1",
                "type": "paragraph",
                "paragraph": {"rich_text": _rich("Stock is counted weekly.")},
                "has_children": False,
            },
        ],
    )


def _seed(store_root: Path, body: str, when: datetime) -> None:
    SnapshotStore(store_root).record(
        PendingCapture(
            page_id=ROOT,
            body=body,
            title="Price handling",
            url=f"https://app.notion.com/p/{ROOT}",
            source="api",
            captured_at=when,
        )
    )


@cache
def _server() -> MCPServer:
    """One server for the module — the tools read the store per call, not at build."""
    return build_server()


def _call(tool: str, arguments: dict[str, Any]) -> CallToolResult:
    result = async_to_sync(_server().call_tool)(tool, arguments)
    assert isinstance(result, CallToolResult)
    return result


def _payload(result: CallToolResult) -> dict[str, Any]:
    """*result*'s structured output, peeled out of mcp's single-key envelope."""
    value = result.structured_content
    assert isinstance(value, dict)
    return value["result"] if set(value) == {"result"} else value


def _refusal(tool: str, arguments: dict[str, Any]) -> str:
    """The message a refused call carries — what the agent is left holding."""
    with pytest.raises(ToolError) as raised:
        _call(tool, arguments)
    return str(raised.value)


def _annotations(tool: str) -> ToolAnnotations:
    registered = {each.name: each for each in asyncio.run(_server().list_tools())}
    annotations = registered[tool].annotations
    assert annotations is not None
    return annotations


@pytest.mark.django_db
class TestRegistration:
    def test_the_diff_tool_is_registered_read_only(self) -> None:
        assert _annotations("notion_page_diff").read_only_hint

    def test_the_snapshot_tool_declares_the_write_it_makes(self) -> None:
        annotations = _annotations("notion_page_snapshot")

        assert not annotations.read_only_hint
        assert not annotations.destructive_hint

    def test_the_server_instructions_name_both_tools(self) -> None:
        instructions = _server().instructions or ""

        assert "notion_page_diff(" in instructions
        assert "notion_page_snapshot(" in instructions


class TestGroupDeclaration:
    """The terms this group reaches the agent surface on — the server refuses it without them."""

    def test_the_snapshot_tool_names_the_seam_its_write_goes_through(self) -> None:
        seams = mcp_tools.GROUP.seams

        assert "capture_tree" in seams["notion_page_snapshot"]
        assert "t3 teatree notion snapshot" in seams["notion_page_snapshot"]

    def test_no_tool_here_mutates_without_naming_its_seam(self) -> None:
        assert mcp_tools.GROUP.undeclared_write_tools == ()

    def test_the_group_requires_notion_and_slack(self) -> None:
        assert mcp_tools.GROUP.requires == frozenset({Service.NOTION, Service.SLACK})


@pytest.mark.django_db
class TestDiffTool:
    def test_returns_the_changed_blocks_and_counts_not_a_rendered_report(self, store_root: Path) -> None:
        _seed(store_root, BEFORE, MONDAY)
        _seed(store_root, AFTER, WEDNESDAY)

        payload = _payload(_call("notion_page_diff", {"page": ROOT, "since": TUESDAY_SPEC}))

        assert payload["counts"] == {"changed": 1, "added": 0, "removed": 0}
        change = payload["pages_covered"][0]["changes"][0]
        assert change["section"] == "Scope"
        assert change["before"] == "The price is held for 2 hours after checkout."
        assert change["after"] == "The price is held for 5 hours after checkout."

    def test_accepts_the_same_relative_time_forms_the_cli_accepts(self, store_root: Path) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        _seed(store_root, BEFORE, now - timedelta(days=3))
        _seed(store_root, AFTER, now)

        payload = _payload(_call("notion_page_diff", {"page": ROOT, "since": "2d"}))

        assert payload["counts"]["changed"] == 1

    def test_a_window_with_no_baseline_is_an_error_naming_the_oldest_capture_held(self, store_root: Path) -> None:
        _seed(store_root, AFTER, WEDNESDAY)

        refusal = _refusal("notion_page_diff", {"page": ROOT, "since": TUESDAY_SPEC})

        assert WEDNESDAY.isoformat() in refusal
        assert "nearest=true on the MCP tool" in refusal

    def test_nearest_diffs_from_the_oldest_capture_and_says_so(self, store_root: Path) -> None:
        _seed(store_root, BEFORE, WEDNESDAY)
        _seed(store_root, AFTER, WEDNESDAY.replace(hour=18))

        payload = _payload(_call("notion_page_diff", {"page": ROOT, "since": TUESDAY_SPEC, "nearest": True}))

        assert payload["nearest_used"] is True
        assert payload["effective_since"] == WEDNESDAY.isoformat()

    def test_a_page_never_captured_is_an_error_not_an_empty_diff(self) -> None:
        assert "no captures held" in _refusal("notion_page_diff", {"page": ROOT, "since": TUESDAY_SPEC})

    def test_an_unreadable_since_is_refused_with_the_forms_it_accepts(self) -> None:
        refusal = _refusal("notion_page_diff", {"page": ROOT, "since": "last thursday-ish"})

        assert "an age (90m, 36h, 2d, 3w)" in refusal

    def test_a_window_spanning_two_renderers_is_refused(self, store_root: Path) -> None:
        _seed(store_root, BEFORE, MONDAY)
        SnapshotStore(store_root).record(
            PendingCapture(
                page_id=ROOT,
                body=AFTER,
                title="Price handling",
                url="",
                source="mcp",
                captured_at=WEDNESDAY,
            )
        )

        assert "renderer" in _refusal("notion_page_diff", {"page": ROOT, "since": TUESDAY_SPEC})

    def test_a_reference_carrying_no_page_id_is_refused(self) -> None:
        refusal = _refusal("notion_page_diff", {"page": "not-a-page", "since": TUESDAY_SPEC})

        assert "carries no Notion object id" in refusal


@pytest.mark.django_db
class TestSnapshotTool:
    def test_captures_the_live_page_into_the_history(self, store_root: Path, notion: FakeNotion) -> None:
        with patch("teatree.seam_default.mcp_tools.build_notion_client", return_value=notion):
            payload = _payload(_call("notion_page_snapshot", {"page": ROOT}))

        assert [entry["page_id"] for entry in payload["captured"]] == [ROOT]
        assert payload["captured"][0]["body_was_new"] is True
        newest = SnapshotStore(store_root).newest(ROOT)
        assert newest is not None
        assert "Stock is counted weekly." in newest.body

    def test_recapturing_an_unchanged_page_records_the_look_without_a_new_body(self, notion: FakeNotion) -> None:
        with patch("teatree.seam_default.mcp_tools.build_notion_client", return_value=notion):
            _call("notion_page_snapshot", {"page": ROOT})
            payload = _payload(_call("notion_page_snapshot", {"page": ROOT}))

        assert payload["captured"][0]["body_was_new"] is False

    def test_routes_the_credential_through_the_named_overlay(self, notion: FakeNotion) -> None:
        with patch("teatree.seam_default.mcp_tools.build_notion_client", return_value=notion) as build:
            _call("notion_page_snapshot", {"page": ROOT, "overlay": "t3-teatree"})

        build.assert_called_once_with("t3-teatree")

    def test_an_absent_token_reaches_the_caller_naming_the_pass_entry(self) -> None:
        absent = NotionTokenMissingError("no NOTION_TOKEN; `pass insert notion/integration-token`")
        with patch("teatree.seam_default.mcp_tools.build_notion_client", side_effect=absent):
            refusal = _refusal("notion_page_snapshot", {"page": ROOT})

        assert "notion/integration-token" in refusal


class TestSurfaceParity:
    """Both surfaces answer from one seam, so neither can drift from the other."""

    def test_the_capture_payload_matches_the_one_the_cli_emits(
        self, notion: FakeNotion, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("teatree.ops.management.commands.notion.build_notion_client", return_value=notion),
            pytest.raises(SystemExit),
        ):
            call_command("notion", "snapshot", ROOT, json_output=True)
        from_cli = json.loads(capsys.readouterr().out)
        with patch("teatree.seam_default.mcp_tools.build_notion_client", return_value=notion):
            from_tool = async_to_sync(mcp_tools.notion_page_snapshot)(ROOT)

        assert from_tool["skipped"] == from_cli["skipped"]
        assert from_tool["captured"][0]["content_sha256"] == from_cli["captured"][0]["content_sha256"]
        assert set(from_tool["captured"][0]) == set(from_cli["captured"][0])

    def test_the_diff_payload_matches_the_json_the_cli_renders(
        self, store_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed(store_root, BEFORE, MONDAY)
        _seed(store_root, AFTER, WEDNESDAY)

        with pytest.raises(SystemExit):
            call_command("notion", "diff", ROOT, since=TUESDAY_SPEC, output_format="json")
        from_cli = json.loads(capsys.readouterr().out)
        from_tool = async_to_sync(mcp_tools.notion_page_diff)(ROOT, since=TUESDAY_SPEC)

        assert from_tool == from_cli


class TestOwnerAskTools(TestCase):
    def setUp(self) -> None:
        register_owner()

    def test_show_and_status_share_the_cli_documents(self) -> None:
        ask = filed_ask("Finish the synthetic coordinator.  Keep these words verbatim.")
        assert _payload(_call("owner_ask_show", {"ask_id": ask.pk})) == json.loads(
            asks("show", str(ask.pk), "--json")[1]
        )
        assert _payload(_call("owner_ask_status", {})) == json.loads(asks("status", "--json")[1])
        assert _annotations("owner_ask_status").read_only_hint
        assert _annotations("owner_ask_show").read_only_hint
        for name in ("owner_ask_status", "owner_ask_show"):
            assert f"{name}(" in (_server().instructions or "")

    def test_raising_an_obligation_files_the_row_the_session_verb_files(self) -> None:
        arguments = {
            "deferral": {
                "what": "Watch the default branch CI for a week.",
                "why": "A red main would hide behind a green merge request.",
                "due": "2026-11-25",
                "condition": "date_reached",
                "condition_args": {"date": "2026-11-25"},
            }
        }

        raised = _payload(_call("asks_raise_obligation", arguments))

        ask = OwnerAsk.objects.get()
        assert raised == {"ask_id": ask.pk, "ref": f"ask:{ask.pk}", "key": ask.origin_key}
        assert (ask.condition, ask.condition_args, ask.due_at.date().isoformat()) == (
            "date_reached",
            {"date": "2026-11-25"},
            "2026-11-25",
        )
        assert not _annotations("asks_raise_obligation").read_only_hint
        assert "asks_raise_obligation(" in (_server().instructions or "")

    def test_obligations_refuse_non_admins_before_the_tool_body(self) -> None:
        for role in (AskerLevel.COLLEAGUE, AskerLevel.UNKNOWN):
            caller = Caller("gitlab:someone", role, CallerKind.PERSON, "test")
            with (
                self.subTest(role=role),
                acting_as(caller),
                patch("teatree.seam_default.mcp_tools._raise_obligation") as raise_obligation,
                pytest.raises(ToolError, match=r"only an admin|not a registered person"),
            ):
                _call("asks_raise_obligation", {"deferral": {"what": "Watch it.", "due": "2026-11-25"}})
            raise_obligation.assert_not_called()
        assert not OwnerAsk.objects.exists()

    def test_the_role_and_host_ticket_a_session_names_are_carried_onto_the_row(self) -> None:
        host = Ticket.objects.create(issue_url="https://example.invalid/host/-/issues/3", overlay="t3-teatree")
        arguments = {
            "deferral": {
                "what": "Watch the default branch CI for a week.",
                "why": "A red main would hide behind a green merge request.",
                "due": "2026-11-25",
                "role": "devops",
                "ticket": host.pk,
            }
        }

        _payload(_call("asks_raise_obligation", arguments))

        ask = OwnerAsk.objects.get()
        assert (ask.role, ask.ticket_id) == ("devops", host.pk)

    def test_an_unregistered_condition_reaches_the_caller_as_a_tool_error(self) -> None:
        refusal = _refusal(
            "asks_raise_obligation", {"deferral": {"what": "Watch it.", "due": "2026-11-25", "condition": "nice"}}
        )

        assert "no condition named 'nice'" in refusal
        assert not OwnerAsk.objects.exists()

    def test_a_missing_ask_reaches_the_real_caller_as_a_tool_error(self) -> None:
        assert "no ask:99999" in _refusal("owner_ask_show", {"ask_id": 99999})

    def test_unreadable_status_reaches_the_caller_as_a_tool_error(self) -> None:
        with patch("teatree.seam_default.mcp_tools.build", side_effect=DatabaseError("synthetic database failure")):
            assert "synthetic database failure" in _refusal("owner_ask_status", {})


class TestAuthenticatedOwnerAsks(TestCase):
    message_key = "session:s1:u2"

    def setUp(self) -> None:
        self.pool_holder = register_owner()
        self.requester = Operator.objects.create(gitlab_handle="second-admin", role="admin")
        for operator in (self.pool_holder, self.requester):
            user = get_user_model().objects.create_user(username=operator.gitlab_handle)
            OperatorIdentity.objects.create(user=user, platform="gitlab", handle=operator.gitlab_handle)

    def _caller(self, operator: Operator) -> Caller:
        return Caller.person(f"gitlab:{operator.gitlab_handle}", "iap", over_network=True)

    def _message(self, asker: Operator) -> OwnerAskMessage:
        return OwnerAskMessage.objects.capture(
            fingerprint=fingerprint_of("Keep the cache audit on the schedule."),
            source=AskSource.MAC_TRANSCRIPT,
            durable_key=self.message_key,
            asker=asker,
        )

    def test_explicit_selection_files_only_the_paraphrase_and_replays_for_the_same_requester(self) -> None:
        selection = {"request_id": "dd9a7541-2be2-4c0a-bfbc-7631ad154982", "summary": "Schedule the audit."}
        with acting_as(self._caller(self.requester)):
            receipt = _payload(_call("owner_ask_file", selection))
            assert _payload(_call("owner_ask_file", selection)) == receipt
            changed = {**selection, "summary": "Cancel the audit."}
            assert "already" in _refusal("owner_ask_file", changed)

        ask = OwnerAsk.objects.get(pk=receipt["ask_id"])
        message = ask.messages.get()
        assert ask.asker == message.asker == self.requester
        assert message.summary == selection["summary"]
        assert message.provenance == {}
        assert message.shingle_digests == []

        with acting_as(self._caller(self.pool_holder)):
            other_receipt = _payload(_call("owner_ask_file", selection))

        assert other_receipt["ask_id"] != receipt["ask_id"]
        assert OwnerAsk.objects.get(pk=other_receipt["ask_id"]).asker == self.pool_holder

    def test_explicit_capture_lookup_lists_only_the_signed_in_requesters_prompts(self) -> None:
        message = self._message(self.requester)
        other = OwnerAskMessage.objects.capture(
            fingerprint=fingerprint_of("The other account checks a different result."),
            source=AskSource.MAC_TRANSCRIPT,
            durable_key="session:s2:u2",
            asker=self.pool_holder,
        )

        with acting_as(self._caller(self.requester)):
            ordinary = _payload(_call("owner_ask_status", {}))
            lookup = _payload(_call("owner_ask_status", {"include_captures": True}))

        assert ordinary["unfiled"] == []
        assert [row["id"] for row in lookup["unfiled"]] == [message.pk]
        assert other.pk != message.pk

    def test_filing_a_missing_or_other_requesters_message_reports_it_unavailable(self) -> None:
        message = self._message(self.pool_holder)
        with acting_as(self._caller(self.requester)):
            for message_id in (message.pk, message.pk + 1):
                with self.subTest(message_id=message_id):
                    refusal = _refusal("owner_ask_file", {"message_id": message_id, "summary": "Schedule the audit."})
                    assert f"no message:{message_id}" in refusal
        message.refresh_from_db()
        assert message.disposition == Disposition.UNFILED

    def test_filing_refusal_reaches_the_signed_in_requester(self) -> None:
        message = self._message(self.requester)
        with acting_as(self._caller(self.requester)):
            refusal = _refusal("owner_ask_file", {"message_id": message.pk, "summary": ""})

        assert "has no summary" in refusal
        message.refresh_from_db()
        assert message.disposition == Disposition.UNFILED


class TestCallerRole(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=False)

    def test_the_operator_registry_names_each_callers_role(self) -> None:
        Operator.objects.create(gitlab_handle="Boss", role="admin", slack_id="U0BOSS")
        Operator.objects.create(gitlab_handle="amy", slack_id="U0AMY")
        Operator.objects.create(gitlab_handle="gone", slack_id="U0GONE", active=False)

        roles = {key: role_of(key) for key in ("gitlab:boss", "gitlab:amy", "gitlab:gone", "gitlab:nobody", "amy")}

        assert roles == {
            "gitlab:boss": AskerLevel.ADMIN,
            "gitlab:amy": AskerLevel.COLLEAGUE,
            "gitlab:gone": AskerLevel.UNKNOWN,
            "gitlab:nobody": AskerLevel.UNKNOWN,
            "amy": AskerLevel.UNKNOWN,
        }

    def test_every_overlay_tool_is_admin_only_but_a_persons_own_account_reads_and_secret_write(self) -> None:
        own_account = {"slack_read_link", "notion_query_mine", "outlook_messages", "outlook_message", "outlook_events"}
        access = {tool.name: tool.access for tool in mcp_tools.GROUP.tools}

        assert {name for name, entry in access.items() if entry.tool_class is not ToolClass.ADMIN_ONLY} == {
            *own_account,
            "secret_write",
        }
        assert {access[name].tool_class for name in own_account} == {ToolClass.READ_ANY}
        assert access["secret_write"] == OWN_ACCOUNT_WRITE
