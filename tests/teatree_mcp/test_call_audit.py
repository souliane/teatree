"""The audit row of an MCP call records a write-only argument by its name only, in the arguments and the detail."""

import json
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from pydantic import TypeAdapter

from teatree.core.models import McpCallAudit
from teatree.mcp.access import Caller, CallerKind
from teatree.mcp.call_audit import WITHHELD, WriteOnlyText, audited, write_only_arguments
from teatree.types import AskerLevel

_CALLER = Caller("gitlab:amy", AskerLevel.ADMIN, CallerKind.PERSON, "iap", over_network=True)
_CANARY = "write-only-canary-4f1c"


def _call(arguments: dict[str, Any], *, write_only: frozenset[str], failure: str = "") -> None:
    async def run() -> None:
        async with audited(_CALLER, "store_it", arguments, write_only=write_only):
            if failure:
                raise RuntimeError(failure)

    async_to_sync(run)()


class TestTheAuditRow(TestCase):
    def test_a_write_only_argument_is_recorded_by_name_and_the_others_as_given(self) -> None:
        _call({"name": "gitlab", "value": _CANARY}, write_only=frozenset({"value"}))

        assert json.loads(McpCallAudit.objects.get().arguments) == {"name": "gitlab", "value": WITHHELD}

    def test_a_failure_of_a_call_with_a_write_only_argument_records_only_the_exception_type(self) -> None:
        value = f'{_CANARY} "quoted"\nsecond line \\ end'
        with pytest.raises(RuntimeError):
            _call(
                {"value": value}, write_only=frozenset({"value"}), failure=f"refused {value!r} and {json.dumps(value)}"
            )

        row = McpCallAudit.objects.get()
        assert (row.outcome, row.detail) == (McpCallAudit.Outcome.FAILED, "RuntimeError")
        assert _CANARY not in row.arguments

    def test_a_failure_of_a_call_with_no_write_only_argument_keeps_its_text(self) -> None:
        with pytest.raises(RuntimeError):
            _call({"name": "gitlab"}, write_only=frozenset(), failure="the writer is unavailable")

        assert McpCallAudit.objects.get().detail == "RuntimeError: the writer is unavailable"

    def test_a_tool_declaring_nothing_write_only_is_recorded_as_before(self) -> None:
        _call({"value": _CANARY}, write_only=frozenset())

        assert json.loads(McpCallAudit.objects.get().arguments) == {"value": _CANARY}


def test_the_write_only_type_is_a_plain_string_its_schema_marks_write_only() -> None:
    schema = {"properties": {"value": TypeAdapter(WriteOnlyText).json_schema(), "name": {"type": "string"}}}

    assert TypeAdapter(WriteOnlyText).validate_python('{"a": 1}') == '{"a": 1}'
    assert write_only_arguments(schema) == {"value"}
    assert write_only_arguments({}) == frozenset()
