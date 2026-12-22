"""MCP server wiring for teatree's structured search + gate-preserving writes.

:func:`build_server` assembles a fresh :class:`~mcp.server.mcpserver.MCPServer`
instance and registers the read tools (structured search over the internal
model) plus the gate-preserving write tools. The registered tools are thin
``async`` wrappers: MCPServer invokes a tool inside its running event loop, so each
wrapper crosses into Django's synchronous ORM through ``sync_to_async`` (the
framework-standard async-safe boundary) and returns the already-serialized JSON
the underlying function produced.

The full surface is NOT read-only. Alongside the read tools it exposes gate-preserving
write tools (:mod:`teatree.mcp.write_tools` — ``pr_create``, ``pr_merge``,
``notify_user``, ``config_setting_set`` … and the per-service forge/slack writes):
each write handler calls the exact seam the corresponding ``t3`` CLI command
calls, so every gate (shipping-phase FSM, sanctioned-merge keystone, on-behalf
verdict, leak scrub / send-proxy) fires identically on both surfaces. The read
tools carry ``read_only_hint``; the write tools name their gated seam in
:data:`teatree.mcp.write_tools.TOOL_SEAMS`.

``build_server(over_network=True)`` (``t3 mcp serve --http``) serves the durable question inbox and points remote
clients to the ticket and question tools in place of the live mailbox.
Which tools a request is offered follows the role of the signed-in person.

``build_server(read_only=True)`` (``t3 mcp serve --read-only``, what a headless
phase without the ``mcp_write`` capability launches) registers only the tools
annotated ``read_only_hint`` — every core, service, mailbox and overlay tool passes
the one registration choke point, and a tool with no annotation counts as a write.
*allowed_writes* (``--allow-write``) names non-read-only tools such a server still
registers: a phase's deliverable tool or, for planning, reviewing, critic_reviewing and coordinating,
the three peer-mailbox tools. Other read-only phases retain only mailbox self and peers.

The live agent mailbox is a separate, addressed communication surface, present
when the runner binds a task or an operator-authenticated attended child joins a worker.

A registered overlay contributes its own tools through
``overlay.mcp_tool_group()``, which hands over an
:class:`~teatree.core.mcp_tool_group.McpToolGroup` — the tools themselves, not a
registrar the server would have to trust. The server registers them on the same
terms it registers its own: a group whose ``requires`` names an undeclared
service is skipped, and a group carrying a write tool that names no gated seam is
refused whole, so an overlay can no more put an ungated mutation on this surface
than core can.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast, override

from asgiref.sync import sync_to_async
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from mcp.server.mcpserver.tools.base import Tool as RegisteredTool
from mcp.server.mcpserver.tools.base import is_async_callable
from mcp.types import (
    CallToolResult,
    Icon,
    InputRequiredResult,
    ListToolsResult,
    PaginatedRequestParams,
    Tool,
    ToolAnnotations,
)

from teatree.agents.live_mailbox_client import MailboxClient as NeutralMailboxClient
from teatree.backends.types import Service
from teatree.core.models.operator_identity import verified_identity
from teatree.core.overlay import McpToolGroup, OverlayBase
from teatree.core.overlay_loader import get_all_overlays
from teatree.mcp import agent_mailbox, mcp_tool_errors, search, write_tools
from teatree.mcp.access import TOOL_ACCESS, Caller, ToolAccess, acting_as, caller_refusal, current_caller, listed_to
from teatree.mcp.call_audit import CallerRefusedError, audited, write_only_arguments
from teatree.mcp.question_answer_tool import question_inbox
from teatree.mcp.read_only_instructions import read_only_instructions
from teatree.mcp.read_tools import READ_TOOLS
from teatree.mcp.run_session import RunSession, current_run_session
from teatree.mcp.transport_caller import transport_caller
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from teatree.utils.run import redact_secrets

if TYPE_CHECKING:
    from mcp.shared._stream_protocols import ReadStream, WriteStream
    from mcp.shared.message import SessionMessage

logger = logging.getLogger(__name__)

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_CRASH_DETAIL_CAP = 500
# A header line longer than this drops the text after it before redaction.
_CRASH_DETAIL_SCAN_CAP = 20 * _CRASH_DETAIL_CAP


class ToolNameCollisionError(RuntimeError):
    """A second tool claimed a name already registered on this server."""


class UnclassifiedToolError(RuntimeError):
    """A tool reached the server without declaring who may call it."""


@dataclass(frozen=True, slots=True)
class _Surface:
    """Which tools a server carries, by how it is served."""

    read_only: bool = False
    allowed_writes: frozenset[str] = frozenset()
    withheld_writes: frozenset[str] = frozenset()

    def carries(self, name: str, *, is_read: bool) -> bool:
        if is_read:
            return True
        return name not in self.withheld_writes and (not self.read_only or name in self.allowed_writes)


class TeatreeMcpServer(MCPServer):
    """An ``MCPServer`` that refuses a duplicate tool name instead of dropping it.

    ``ToolManager.add_tool`` keeps the incumbent and logs a warning, so a second
    registration of a name disappears with no signal — the contributed tool is
    absent from the surface while its instruction line still advertises it, and
    an overlay that believes it replaced a built-in has in fact replaced nothing.
    Refusing at build time is loud, deterministic, and names both claimants.

    Every tool uses the same admission checks, callable or typed model; a server
    withholds each write its *surface* does not carry: read-only, one not in
    ``allowed_writes``. A tool not annotated ``read_only_hint`` is a write.

    Unexpected tool crashes keep their SDK error type and log, with a redacted
    and bounded cause added to the caller's error text.

    Every tool must carry an access class, and every call is checked against the caller before the tool body runs.
    """

    def __init__(
        self,
        name: str,
        *,
        instructions: "_Instructions",
        surface: _Surface,
        access: Mapping[str, ToolAccess],
        tools: list[RegisteredTool] | None = None,
    ) -> None:
        self.registered_names: set[str] = set()
        self.surface = surface
        self.access = access
        self._instructions = instructions
        admitted = []
        for tool in tools or ():
            handler = self._admitted_handler(tool.fn, tool.name, tool.annotations)
            if handler is not None:
                admitted.append(tool.model_copy(update={"fn": handler, "is_async": is_async_callable(handler)}))
        super().__init__(name, instructions=instructions.text(surface, mailbox=instructions.mailbox), tools=admitted)

    async def serve_run(
        self,
        read_stream: "ReadStream[SessionMessage | Exception]",
        write_stream: "WriteStream[SessionMessage]",
        session: RunSession,
        *,
        mailbox: bool,
    ) -> None:
        """Serve one run's connection on this server, told what that run's session carries."""
        writes = session.served_writes
        surface = _Surface(writes.allowed is not None, writes.allowed or frozenset(), writes.withheld)
        options = self._lowlevel_server.create_initialization_options()
        told = options.model_copy(update={"instructions": self._instructions.text(surface, mailbox=mailbox)})
        await self._lowlevel_server.run(read_stream, write_stream, told)

    @override
    def add_tool(
        self,
        fn: Callable[..., Any],
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Icon] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        # A callable carrying no ``__name__`` (a partial, a callable object) has no name
        # to collide on here; mcp's own name derivation refuses it a line later.
        tool_name = name or getattr(fn, "__name__", "")
        admitted = self._admitted_handler(fn, tool_name, annotations)
        if admitted is None:
            return
        super().add_tool(
            admitted,
            name=name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )

    def _admitted_handler(
        self, fn: Callable[..., Any], tool_name: str, annotations: ToolAnnotations | None
    ) -> Callable[..., Any] | None:
        if tool_name and tool_name not in self.access:
            msg = f"MCP tool {tool_name!r} has no entry in teatree.mcp.access.TOOL_ACCESS, so nobody may call it."
            raise UnclassifiedToolError(msg)
        is_read = bool(annotations and annotations.read_only_hint)
        if not self.surface.carries(tool_name, is_read=is_read):
            return None
        if tool_name:
            if tool_name in self.registered_names:
                msg = (
                    f"MCP tool name {tool_name!r} is already registered; "
                    "a second registration would be silently dropped."
                )
                raise ToolNameCollisionError(msg)
            self.registered_names.add(tool_name)
        return mcp_tool_errors.surface_cause(fn, tool_name)

    def withhold(self, names: frozenset[str]) -> None:
        """Take each tool in *names* off the surface, whatever flag carried it."""
        for name in sorted(names & self.registered_names):
            self.remove_tool(name)
            self.registered_names.discard(name)

    async def tools_listed_to(
        self,
        caller: Caller,
        *,
        read_only: bool = False,
        allowed_writes: frozenset[str] = frozenset(),
        withheld_writes: frozenset[str] = frozenset(),
    ) -> list[Tool]:
        carried = _Surface(read_only, allowed_writes, withheld_writes)
        return [
            tool
            for tool in await self.list_tools()
            if listed_to(caller, self.access.get(tool.name))
            and carried.carries(tool.name, is_read=bool(tool.annotations and tool.annotations.read_only_hint))
        ]

    @override
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        verified = transport_caller(None if context is None else context.request_context.request)
        session = None if verified else current_run_session()
        named = verified if session is None else await session.caller()
        run_env = {RUN_TASK_ENV: str(named.own.task_id)} if named is not None and named.own is not None else {}
        with (
            acting_as(named or current_caller()) as caller,
            verified_identity(verified.key if verified else ""),
            scoped_environ(run_env, remove=(RUN_TASK_ENV,)),
        ):
            tool = self._tool_manager.get_tool(name)
            write_only = write_only_arguments(tool.parameters) if tool is not None else frozenset()
            async with audited(named, name, arguments, write_only=write_only):
                if session is not None and (unlisted := await session.refusal(self, name)):
                    raise CallerRefusedError(unlisted)
                refused = await sync_to_async(caller_refusal, thread_sensitive=True)(
                    caller, name, self.access.get(name), arguments
                )
                if refused:
                    raise CallerRefusedError(refused)
                return await self._call_unshadowed(name, arguments, context)

    @override
    async def _handle_list_tools(
        self, ctx: ServerRequestContext[Any], params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        verified = transport_caller(ctx.request)
        if verified is None and (session := current_run_session()) is not None:
            return ListToolsResult(tools=await session.listed(self))
        caller = verified or current_caller()
        listed = await super()._handle_list_tools(ctx, params)
        return listed.model_copy(
            update={"tools": [tool for tool in listed.tools if listed_to(caller, self.access.get(tool.name))]}
        )

    async def _call_unshadowed(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as unexpected:
            crash = unexpected.__cause__ or unexpected
            detail = ""
            with suppress(Exception):
                detail = redact_secrets(str(crash)[:_CRASH_DETAIL_SCAN_CAP])[:_CRASH_DETAIL_CAP]
            message = f"Error executing tool {name}: {type(crash).__name__}"
            if detail:
                message += f": {detail}"
            raise UnexpectedToolError(message) from crash


# Per-service tool groups, registered iff the service is in the union of
# ``required_third_party_services`` across all registered overlays.
_SERVICE_GROUPS: dict[Service, tuple[str, str]] = {
    Service.GITHUB: ("teatree.mcp.services_forge", "register_github"),
    Service.GITLAB: ("teatree.mcp.services_forge", "register_gitlab"),
    Service.SLACK: ("teatree.mcp.services_slack", "register"),
    Service.NOTION: ("teatree.mcp.services_notion", "register"),
    Service.SENTRY: ("teatree.mcp.services_sentry", "register"),
    Service.SHAREPOINT: ("teatree.mcp.services_sharepoint", "register"),
}


def _required_services() -> frozenset[Service]:
    """The union of declared third-party services across all registered overlays.

    Reads the resolved ``OverlayConfig`` per overlay, so a DB ``overlays``-row
    override is already applied. Resolved once per server build — an overlay or
    override change needs an MCP server restart (same staleness contract as the
    flag-gated ``factory_score`` tool).
    """
    overlays = get_all_overlays()
    if not overlays:
        return frozenset()
    return frozenset().union(*(o.config.required_third_party_services for o in overlays.values()))


def _group_of(name: str, overlay: OverlayBase) -> McpToolGroup | None:
    """*overlay*'s declared tool group, or ``None`` when it declares none or raises.

    An overlay resolves its own credentials and imports its own handlers in this
    hook, so it can fail for reasons that have nothing to do with the other
    overlays sharing the server. One broken contributor loses its own tools, never
    everyone's.
    """
    try:
        return overlay.mcp_tool_group()
    except Exception:
        logger.exception("overlay %r: mcp_tool_group() raised; its tools are not registered", name)
        return None


def _admits(name: str, group: McpToolGroup, declared: frozenset[Service]) -> bool:
    """Whether *group* may reach the surface, on the terms it declared.

    Three refusals, all fail-closed and all whole-group: a service no overlay
    declared (the per-service groups' own contract — no declaration, no tools),
    a tool with no access class, and a write tool naming no gated seam, which is the one thing this surface
    must never carry.
    """
    if undeclared_services := sorted(str(service) for service in group.requires - declared):
        logger.warning(
            "overlay %r: mcp tool group requires undeclared service(s) %s; not registered",
            name,
            ", ".join(undeclared_services),
        )
        return False
    for unfit, why in (
        (group.unclassified_tools, "declare no access class"),
        (group.undeclared_write_tools, "are not read-only and declare no gated seam"),
    ):
        if unfit:
            logger.error("overlay %r: mcp tool(s) %s %s; group not registered", name, ", ".join(unfit), why)
            return False
    return True


def overlay_tool_groups(declared: frozenset[Service]) -> list[tuple[str, McpToolGroup]]:
    """The overlay tool groups admitted onto the surface, named by overlay, in name order."""
    return [
        (name, group)
        for name, overlay in sorted(get_all_overlays().items())
        if (group := _group_of(name, overlay)) is not None and _admits(name, group, declared)
    ]


def _write_tool_names(overlay_groups: list[tuple[str, McpToolGroup]]) -> frozenset[str]:
    overlay_writes = (tool.name for _, group in overlay_groups for tool in group.tools if tool.is_write)
    return frozenset(write_tools.TOOL_SEAMS).union(agent_mailbox.TOOL_SEAMS, overlay_writes)


def declared_write_tool_seams(declared: frozenset[Service]) -> dict[str, str]:
    """Every write tool that names a gated seam — core's plus every admitted overlay's.

    The full seam allowlist for this surface: ``write_tools.TOOL_SEAMS`` is only
    core's half, and a guard that reads it alone cannot see an overlay's tools at all.
    """
    seams = dict(write_tools.TOOL_SEAMS)
    if agent_mailbox.MailboxClient.from_env() is not None:
        seams |= agent_mailbox.TOOL_SEAMS
    for _, group in overlay_tool_groups(declared):
        seams |= group.seams
    return seams


_PREAMBLE = (
    "Structured search + gate-preserving writes over teatree's internal model. "
    "Prefer these tools over shelling out to `t3 ... list` and parsing text; when unsure "
    "which `t3` command exists, call command_search first. The read tools are read-only; "
    "the Teatree write tools each wrap the exact seam the `t3` CLI calls, so every FSM / "
    "merge / on-behalf / leak gate fires identically."
)


@dataclass(frozen=True, slots=True)
class _Instructions:
    """What a connection is told about the tools, which depends on what it may write and whether it has a mailbox."""

    overlay_groups: list[tuple[str, McpToolGroup]]
    mailbox: bool
    over_network: bool

    def text(self, surface: _Surface, *, mailbox: bool) -> str:
        instructions = (
            _PREAMBLE
            + (
                "\n\nLive agent mailbox (busy peers receive now; idle peers can wake within their window):\n"
                + agent_mailbox.INSTRUCTIONS
                if mailbox
                else ""
            )
            + "".join(f"\n\nOverlay tools ({name}):\n{group.instructions}" for name, group in self.overlay_groups)
            + (agent_mailbox.NETWORK_INSTRUCTIONS if self.over_network else "")
        )
        if not surface.read_only:
            return instructions
        return read_only_instructions(
            instructions, withheld=_write_tool_names(self.overlay_groups), allowed_writes=surface.allowed_writes
        )


# ast-grep-ignore: ac-django-no-complexity-suppressions
async def _ticket_search(  # noqa: PLR0913 — MCP tool surface; each kwarg is a documented, keyword-only filter exposed 1:1 in the tool input schema, not an internal design smell.
    *,
    overlay: str | None = None,
    state: str | None = None,
    kind: str | None = None,
    role: str | None = None,
    text: str | None = None,
    in_flight: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Search tickets by overlay, lifecycle state, kind, role, or free text.

    Set ``in_flight=true`` to list only tickets that are not yet delivered or
    ignored. ``text`` matches the issue URL, the short description, and the
    durable per-ticket context. Returns the matching tickets, newest first.
    """
    return await sync_to_async(search.ticket_search, thread_sensitive=True)(
        overlay=overlay,
        state=state,
        kind=kind,
        role=role,
        text=text,
        in_flight=in_flight,
        limit=limit,
    )


_READ_TOOLS: dict[str, Callable[..., Awaitable[Any]]] = {"ticket_search": _ticket_search, **READ_TOOLS}
_NETWORK_READ_TOOLS = {"question_inbox": question_inbox}


def build_server(
    *,
    read_only: bool = False,
    allowed_writes: frozenset[str] = frozenset(),
    mailbox_client: NeutralMailboxClient | None = None,
    over_network: bool = False,
) -> TeatreeMcpServer:
    """Assemble a fresh stdio MCP server with the read + gate-preserving write tools.

    Returns a new instance on every call (no import-time global) so tests can
    build and introspect a server in isolation. Django must already be
    configured (the ``t3 mcp serve`` entry point calls ``ensure_django`` first).
    *read_only* withholds every write tool not named in *allowed_writes* and drops
    its contributed overlay instruction line when present. *over_network* points to the durable ticket tools.
    """
    declared = _required_services()
    overlay_groups = overlay_tool_groups(declared)
    mailbox_client = None if over_network else mailbox_client or agent_mailbox.MailboxClient.from_env()

    tool_access = TOOL_ACCESS | {tool: access for _, group in overlay_groups for tool, access in group.access.items()}
    surface = _Surface(read_only, allowed_writes)
    instructions = _Instructions(overlay_groups, mailbox=mailbox_client is not None, over_network=over_network)
    server = TeatreeMcpServer(
        "teatree", instructions=instructions, surface=surface, access=tool_access, tools=write_tools.constructor_tools()
    )
    for name, handler in _READ_TOOLS.items():
        server.add_tool(handler, name=name, annotations=_READ_ONLY)
    for service, (module_path, registrar_name) in sorted(_SERVICE_GROUPS.items()):
        if service in declared:
            register_group = cast("Callable[[MCPServer], None]", getattr(import_module(module_path), registrar_name))
            register_group(server)
    write_tools.register_callables(server)
    if over_network:
        for name, handler in _NETWORK_READ_TOOLS.items():
            server.add_tool(handler, name=name, annotations=_READ_ONLY)
    else:
        agent_mailbox.register(server, client=mailbox_client)
    # Last, and tool by tool rather than through a registrar the overlay owns:
    # the server is what puts a contributed tool on the surface, so a name it has
    # already given out is refused here rather than silently discarded by mcp.
    for _, group in overlay_groups:
        for tool in group.tools:
            server.add_tool(tool.handler, name=tool.name, annotations=tool.annotations)
    return server
