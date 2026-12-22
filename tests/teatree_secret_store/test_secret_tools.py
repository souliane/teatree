"""``secret_write`` stores the signed-in person's own secret through the secrets page's seam, and records no value.

The caller arrives as the HTTPS transport names it, so the access check, the tool body and the audit row all run the
production path; only the secret writer's socket is replaced, except where its absence is the point.
"""

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.models import McpCallAudit
from teatree.mcp.access import LOCAL_ADMIN, Caller, acting_as
from teatree.mcp.call_audit import WITHHELD
from teatree.mcp.server import TeatreeMcpServer, build_server
from teatree.mcp.transport_caller import CALLER_STATE
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.operator import OperatorRole
from teatree.secret_store.factory_secrets import FactoryStoreError
from teatree.secret_store.secret_manager import mounted_container
from teatree.secret_writer.client import PutResult, SecretWriterClient

pytestmark = pytest.mark.usefixtures("factory_scene")

CANARY = "secret-write-canary-0123456789"


@cache
def _server() -> TeatreeMcpServer:
    return build_server(over_network=True)


def _signed_in(key: str) -> Any:
    caller = Caller.person(key, "iap", over_network=True)
    return SimpleNamespace(
        request_context=SimpleNamespace(request=SimpleNamespace(state=SimpleNamespace(**{CALLER_STATE: caller})))
    )


@contextmanager
def _writer() -> Iterator[MagicMock]:
    versions = iter(range(1, 100))
    with patch.object(
        SecretWriterClient, "put", side_effect=lambda kind, handle, label, _value: PutResult(kind, str(next(versions)))
    ) as put:
        yield put


class SecretWriteCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.create(gitlab_handle="bo", slack_id="U0BO", role=OperatorRole.COLLABORATOR)
        invite("bo")

    def write(self, arguments: dict[str, Any], *, key: str = "gitlab:bo") -> dict[str, Any]:
        result = async_to_sync(_server().call_tool)("secret_write", arguments, _signed_in(key))
        assert CANARY not in json.dumps(result.model_dump(mode="json"))
        assert isinstance(result.structured_content, dict)
        return result.structured_content

    def refusal(self, arguments: dict[str, Any]) -> str:
        with pytest.raises(ToolError) as raised:
            self.write(arguments)
        return str(raised.value)

    def assert_audited_by_name_only(self, outcome: McpCallAudit.Outcome) -> None:
        row = McpCallAudit.objects.get()
        assert (row.caller_key, row.tool, row.outcome) == ("gitlab:bo", "secret_write", outcome)
        assert json.loads(row.arguments)["value"] == WITHHELD
        assert all(CANARY not in str(column) for column in McpCallAudit.objects.values().get().values())


class TestAPersonStoresTheirOwnSecret(SecretWriteCase):
    def test_a_colleague_over_https_stores_their_own_secret_through_the_seam_and_gets_no_value_back(self) -> None:
        with _writer() as put:
            stored = self.write({"name": "gitlab", "value": CANARY})

        put.assert_called_once_with("gitlab", "bo", None, CANARY)
        row = UserSecret.objects.get()
        assert stored == {
            "secret": "factory-user-gitlab-bo",
            "version": "1",
            "fingerprint": row.fingerprint,
            "state": "active",
        }
        assert (row.operator.gitlab_handle, row.plugged_by) == ("bo", "gitlab:bo over MCP")
        self.assert_audited_by_name_only(McpCallAudit.Outcome.OK)

    def test_a_second_write_adds_a_version_to_the_same_secret(self) -> None:
        with _writer():
            self.write({"name": "claude", "value": CANARY, "label": "max"})
            stored = self.write({"name": "claude", "value": f"{CANARY}-next", "label": "max"})

        assert (stored["secret"], stored["version"]) == ("factory-user-claude-bo--max", "2")
        assert UserSecret.objects.count() == 1

    def test_a_value_shaped_like_json_is_stored_as_given(self) -> None:
        shaped = '{"token": "' + CANARY + '"}'
        with _writer() as put:
            self.write({"name": "notion", "value": shaped})

        assert put.call_args.args[3] == shaped

    def test_the_value_is_offered_as_a_write_only_argument(self) -> None:
        listed = {tool.name: tool for tool in async_to_sync(_server().list_tools)()}

        assert listed["secret_write"].input_schema["properties"]["value"]["writeOnly"] is True
        assert not listed["secret_write"].annotations.read_only_hint
        assert "secret_write(" in (_server().instructions or "")


class TestWhatIsRefused(SecretWriteCase):
    def test_a_factory_secret_is_refused_as_the_set_command_refuses_it(self) -> None:
        with _writer() as put:
            refused = self.refusal({"name": "gitlab_token", "value": CANARY})

        assert refused.endswith(str(FactoryStoreError.write_refused("gitlab_token", mounted_container("gitlab_token"))))
        put.assert_not_called()
        self.assert_audited_by_name_only(McpCallAudit.Outcome.FAILED)

    def test_the_seam_refuses_a_label_on_a_one_per_person_kind(self) -> None:
        with _writer() as put:
            refused = self.refusal({"name": "gitlab", "value": CANARY, "label": "second"})

        assert "takes no label" in refused
        put.assert_not_called()
        self.assert_audited_by_name_only(McpCallAudit.Outcome.FAILED)

    def test_a_refused_value_with_quotes_and_a_line_break_leaves_only_the_exception_type_in_the_audit(self) -> None:
        with _writer() as put:
            refused = self.refusal({"name": "notion", "value": f'{CANARY} "quoted"\nsecond line'})

        assert refused.endswith("the value spans several lines; a secret is one line")
        put.assert_not_called()
        self.assert_audited_by_name_only(McpCallAudit.Outcome.FAILED)
        assert McpCallAudit.objects.get().detail == "ToolError"

    def test_an_absent_secret_writer_is_refused_and_nothing_is_recorded_as_stored(self) -> None:
        refused = self.refusal({"name": "slack", "value": CANARY})

        assert refused.endswith(": the secret writer is unavailable")
        assert not UserSecret.objects.exists()
        self.assert_audited_by_name_only(McpCallAudit.Outcome.FAILED)

    def test_a_caller_who_is_no_registered_person_is_refused(self) -> None:
        with acting_as(LOCAL_ADMIN), _writer() as put, pytest.raises(ToolError, match="not an active registered"):
            async_to_sync(_server().call_tool)("secret_write", {"name": "gitlab", "value": CANARY})

        put.assert_not_called()


class TestNothingLogsTheValue(SecretWriteCase):
    def test_no_log_record_carries_the_value_on_success_or_refusal(self) -> None:
        with self.assertLogs(level=logging.DEBUG) as logs, _writer():
            logging.getLogger(__name__).debug("start")
            self.write({"name": "anthropic", "value": CANARY, "label": "work"})
            for arguments in (
                {"name": "gitlab_token", "value": CANARY},
                {"name": "notion", "value": f'{CANARY} "quoted"\nsecond line'},
            ):
                with pytest.raises(ToolError):
                    self.write(arguments)
        with self.assertLogs(level=logging.DEBUG) as unavailable:
            logging.getLogger(__name__).debug("start")
            with pytest.raises(ToolError):
                self.write({"name": "slack", "value": CANARY})

        assert all(CANARY not in line for line in [*logs.output, *unavailable.output])
