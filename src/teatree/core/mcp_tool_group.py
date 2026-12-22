"""What an overlay contributes to the teatree MCP server, and on what terms.

Declarative rather than a bare registrar callback: the server has to judge a
contributed tool BEFORE it reaches the agent surface — is it a write, and if so
which gated seam does it wrap — and a callback that registers whatever it likes
leaves nothing to judge until the tool is already registered. So the group hands
over its tools, and the server does the registering.

The two declarations are the ones the built-in groups already answer for
themselves: ``requires`` is the per-service fail-closed gate
(``OverlayConfig.required_third_party_services``), and ``McpTool.seam`` is the
overlay seam declaration.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple

from teatree.backends.types import Service

if TYPE_CHECKING:
    from mcp.types import ToolAnnotations

    from teatree.core.gates.run_step_gate import StepName


class ToolClass(StrEnum):
    READ_ANY = "read_any"
    OWN_SCOPE = "own_scope"
    ADMIN_ONLY = "admin_only"
    BY_ARGUMENT = "by_argument"
    OWN_MESSAGE = "own_message"


class SubjectKind(StrEnum):
    TICKET = "ticket"
    TASK = "task"
    WORKTREE = "worktree"
    QUESTION = "question"
    ISSUE = "issue"
    MERGE_CLEAR = "merge_clear"
    PULL_REQUEST = "pull_request"


class Subject(NamedTuple):
    kind: SubjectKind
    ref: str


@dataclass(frozen=True)
class ToolAccess:
    tool_class: ToolClass
    subject_kind: SubjectKind | None = None
    argument: str = ""
    #: Whether a colleague may use this write over the network; an admin may use every tool wherever it is served.
    colleague_over_network: bool = False
    #: A run may call it only as the admin's coordinator, even on its own ticket.
    coordinator_only: bool = False
    #: How this write names the step of a ticket it records; a run names only a step of its own.
    step_name: "StepName | None" = None
    #: Whether a run may use an admin-only tool that names no subject, so nothing holds it to the run's own work.
    served_to_runs: bool = False

    @property
    def closed_to_runs(self) -> bool:
        """An admin-only tool with no subject is served to a run only where its entry says so."""
        unbounded = self.tool_class is ToolClass.ADMIN_ONLY and self.subject_kind is None
        return self.coordinator_only or (unbounded and not self.served_to_runs)

    def step_of(self, arguments: Mapping[str, Any]) -> "tuple[StepName, str] | None":
        return None if self.step_name is None else (self.step_name, str(arguments.get(self.step_name, "")))

    def subject_of(self, arguments: Mapping[str, Any]) -> Subject | None:
        return None if self.subject_kind is None else Subject(self.subject_kind, str(arguments.get(self.argument, "")))


@dataclass(frozen=True)
class McpTool:
    """One tool an overlay contributes, with the gated seam a write of it wraps.

    ``seam`` names the core function the
    handler calls, and the gates it carries. It is blank for a read.
    """

    name: str
    handler: Callable[..., Any]
    annotations: "ToolAnnotations"
    seam: str = ""
    access: ToolAccess | None = None

    @property
    def is_write(self) -> bool:
        """Whether this tool mutates anything — an absent read-only hint counts as one."""
        return not (self.annotations and self.annotations.read_only_hint)

    @property
    def declares_its_seam(self) -> bool:
        return not self.is_write or bool(self.seam.strip())


@dataclass(frozen=True)
class McpToolGroup:
    """An overlay's own MCP tools, on the same fail-closed terms as a built-in group.

    ``requires`` names the third-party services the group's tools actually talk
    to; the server registers the group only when every one of them is declared,
    exactly as it gates its own per-service groups. ``instructions`` is the prose
    the server appends under the overlay's name — a tool the instructions never
    mention is a tool no agent reaches for, so the group is registered whole or
    not at all.
    """

    tools: tuple[McpTool, ...]
    instructions: str
    requires: frozenset[Service] = frozenset()

    @property
    def tool_names(self) -> frozenset[str]:
        return frozenset(tool.name for tool in self.tools)

    @property
    def undeclared_write_tools(self) -> tuple[str, ...]:
        """The write tools naming no seam — each one an ungated mutation on the agent surface."""
        return tuple(tool.name for tool in self.tools if not tool.declares_its_seam)

    @property
    def unclassified_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools if tool.access is None)

    @property
    def access(self) -> dict[str, ToolAccess]:
        return {tool.name: tool.access for tool in self.tools if tool.access is not None}

    @property
    def seams(self) -> dict[str, str]:
        """Every tool in this group that names a seam."""
        return {tool.name: tool.seam for tool in self.tools if tool.seam.strip()}
