"""A coordinating run's Lane B tool calls pass the same coordinator screen its CLI hook uses, before they run."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.toolsets.abstract import AbstractToolset, ToolsetTool
from pydantic_ai.toolsets.wrapper import WrapperToolset

from teatree.agents.lane_b.filesystem import PathTraversalError, resolve_readable, resolve_within
from teatree.agents.lane_b.tool_names import TOOL_READ

if TYPE_CHECKING:
    from teatree.agents.claude_coordinator_limits import CoordinatorLimits

MCP_TOOL_PREFIX = "mcp__teatree__"


def screened_arguments(
    tool: str, tool_args: dict[str, Any], root: Path | None, read_roots: tuple[Path, ...] = ()
) -> dict[str, Any]:
    """The arguments under the classifier's names, with the path the tool itself would act on."""
    from teatree.agents.coordinator_classify import classifier_arguments

    given = classifier_arguments(tool, tool_args)
    path = given.get("file_path")
    if root is None or not isinstance(path, str) or not path:
        return given
    try:
        acted_on = resolve_readable(root, read_roots, path) if tool == TOOL_READ else resolve_within(root, path)
    except PathTraversalError:
        return given
    return {**given, "file_path": str(acted_on)}


@dataclass
class CoordinatorScreenToolset(WrapperToolset[None]):
    screen: "CoordinatorLimits | None" = None
    prefix: str = ""
    root: Path | None = None
    read_roots: tuple[Path, ...] = ()

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[None], tool: ToolsetTool[None]
    ) -> Any:  # noqa: ANN401 — the ``WrapperToolset.call_tool`` contract is ``-> Any``; matched here.
        qualified = f"{self.prefix}{name}"
        if self.screen is not None and (
            held := await self.screen.screen(
                qualified,
                screened_arguments(qualified, tool_args, self.root, self.read_roots),
                str(self.root or ""),
            )
        ):
            raise ModelRetry(held[0])
        return await super().call_tool(name, tool_args, ctx, tool)


def screened(
    toolsets: Sequence[AbstractToolset[None]],
    screen: "CoordinatorLimits | None",
    *,
    prefix: str = "",
    root: Path | None = None,
    read_roots: tuple[Path, ...] = (),
) -> list[AbstractToolset[None]]:
    """*toolsets* behind the run's coordinator screen; a run with none gets them as they are."""
    if screen is None:
        return list(toolsets)
    return [
        CoordinatorScreenToolset(wrapped=toolset, screen=screen, prefix=prefix, root=root, read_roots=read_roots)
        for toolset in toolsets
    ]
