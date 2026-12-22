import json
import logging
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Any

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from teatree.core.models import McpCallAudit
from teatree.mcp.access import Caller

logger = logging.getLogger(__name__)

WITHHELD = "(withheld)"

#: A tool argument the audit row records by name only; plain ``str`` so the SDK never parses it as JSON first.
WriteOnlyText = Annotated[str, Field(json_schema_extra={"writeOnly": True})]


class CallerRefusedError(ToolError):
    pass


def write_only_arguments(schema: Mapping[str, Any]) -> frozenset[str]:
    """The arguments a tool's input schema marks ``writeOnly``: what :data:`WriteOnlyText` declares."""
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return frozenset()
    return frozenset(
        name for name, spec in properties.items() if isinstance(spec, Mapping) and spec.get("writeOnly") is True
    )


@dataclass(frozen=True)
class _Call:
    caller: Caller
    tool: str
    arguments: Mapping[str, Any]
    write_only: frozenset[str] = frozenset()
    started: float = field(default_factory=monotonic)

    def recorded_arguments(self) -> str:
        shown = {name: WITHHELD if name in self.write_only else value for name, value in self.arguments.items()}
        return json.dumps(shown, default=str, sort_keys=True)

    def detail_of(self, ended: BaseException, text: str) -> str:
        """*text*, or only the exception's type when the call carries a write-only argument its text may quote."""
        return type(ended.__cause__ or ended).__name__ if self.write_only else text

    def record(self, outcome: McpCallAudit.Outcome, detail: str) -> None:
        try:
            McpCallAudit.objects.create(
                caller_key=self.caller.key,
                caller_source=self.caller.source,
                tool=self.tool,
                outcome=outcome,
                detail=McpCallAudit.bounded(detail),
                arguments=McpCallAudit.bounded(self.recorded_arguments()),
                duration_ms=int((monotonic() - self.started) * 1000),
            )
        except Exception:
            logger.exception("MCP call audit row not written: %s by %s (%s)", self.tool, self.caller.key, outcome)


@asynccontextmanager
async def audited(
    caller: Caller | None, tool: str, arguments: Mapping[str, Any], *, write_only: frozenset[str] = frozenset()
) -> AsyncGenerator[None]:
    if caller is None:
        yield
        return
    call = _Call(caller, tool, arguments, write_only)
    outcome, detail = McpCallAudit.Outcome.OK, ""
    try:
        yield
    except CallerRefusedError as refused:
        outcome, detail = McpCallAudit.Outcome.REFUSED, call.detail_of(refused, str(refused))
        raise
    except BaseException as failed:
        text = f"{type(failed.__cause__ or failed).__name__}: {failed}"
        outcome, detail = McpCallAudit.Outcome.FAILED, call.detail_of(failed, text)
        raise
    finally:
        await sync_to_async(call.record, thread_sensitive=True)(outcome, detail)
