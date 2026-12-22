"""The teatree MCP tools of a Lane B run, served from the worker's own process.

The worker answers each tool call itself from the one server it holds, instead of starting a stdio server process
per task. What serves them lives above this layer (:mod:`teatree.mcp.in_process`), so it is named here, not imported,
and this module only adapts what it offers into a pydantic_ai toolset.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import import_module
from typing import Any, Protocol

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets.abstract import AbstractToolset, ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from teatree.agents.lane_b.coordinator_screen import MCP_TOOL_PREFIX

SERVING_MODULE = "teatree.mcp.in_process"
_ARGUMENTS = SchemaValidator(core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema()))


class ServedTool(Protocol):
    name: str
    description: str | None
    input_schema: dict[str, Any]


class McpServing(Protocol):
    async def tools(self) -> Sequence[ServedTool]: ...

    async def call(self, name: str, arguments: dict[str, Any]) -> object: ...


type ServingFactory = Callable[[Sequence[str], int | None], McpServing]


@dataclass
class InProcessMcpToolset(AbstractToolset[None]):
    serving: McpServing

    @property
    def id(self) -> str:
        return "teatree-mcp"

    async def get_tools(self, ctx: RunContext[None]) -> dict[str, ToolsetTool[None]]:
        del ctx
        return {
            f"{MCP_TOOL_PREFIX}{tool.name}": ToolsetTool(
                toolset=self,
                tool_def=ToolDefinition(
                    name=f"{MCP_TOOL_PREFIX}{tool.name}",
                    description=tool.description,
                    parameters_json_schema=tool.input_schema,
                ),
                max_retries=1,
                args_validator=_ARGUMENTS,
            )
            for tool in await self.serving.tools()
        }

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[None], tool: ToolsetTool[None]
    ) -> object:
        del ctx, tool
        return await self.serving.call(name.removeprefix(MCP_TOOL_PREFIX), tool_args)


def build_mcp_toolsets(*, serve_flags: Sequence[str], task_id: int | None) -> list[AbstractToolset[None]]:
    serving: ServingFactory = import_module(SERVING_MODULE).InProcessTeatreeMcp
    return [InProcessMcpToolset(serving(serve_flags, task_id))]
