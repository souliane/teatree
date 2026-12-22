from collections.abc import Callable
from dataclasses import dataclass

from teatree.core.connector_keys import Connector
from teatree.core.mcp_tool_group import McpToolGroup


@dataclass(frozen=True, slots=True)
class ConnectorProbe:
    """A check returns False if inconclusive, raises on refusal, and otherwise confirms recovery."""

    connector: Connector
    check: Callable[[], bool | None]


class ConnectorHooks:
    """What an overlay contributes to, and checks before, the work its services serve."""

    def connector_preflight(self) -> list[ConnectorProbe]:
        """Probes run before a loop's tick; one raising ``RuntimeError`` refuses a loop that uses its connector."""
        return []

    def mcp_tool_group(self) -> McpToolGroup | None:
        """The overlay's own tools for the teatree MCP server; none by default.

        The group is registered only on the terms it declares: every service in
        ``requires`` declared by some overlay, and every write tool naming its
        gated seam.
        """
        return None
