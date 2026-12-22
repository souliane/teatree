"""``t3 mcp serve`` — run teatree's structured-search + gate-preserving-write MCP server.

A stdio MCP server an agent adds to its ``mcp.json`` to query teatree's internal
model (tickets, worktrees, PRs, the loop task queue, inbound events) as typed
tool calls instead of shelling out to ``t3 ... list`` and parsing text, and to
write through the same gated seams the CLI uses. ``--read-only`` serves the read
tools plus any write tool an ``--allow-write`` names, and ``--withhold-write`` drops
a write whatever grants it. ``--http`` serves signed-in people over the network:
no mailbox, every read, and the writes the access table opts in. Django is
bootstrapped here (the ORM-touching server import is deferred until after
``ensure_django``, the same shape as ``t3 cost``).
"""

import logging
from typing import Annotated

import typer

from teatree.agents.live_mailbox_client import InteractiveMailboxLease, MailboxClient, NoLiveWorkerError
from teatree.core.mcp_registration import (
    ALLOW_WRITE_ARG,
    AS_OWNER_ARG,
    COLLEAGUE_ARG,
    INTERACTIVE_ARG,
    READ_ONLY_ARG,
    WITHHOLD_WRITE_ARG,
    StdioLaunch,
)
from teatree.mcp.serve_lifecycle import parent_death_watch, reap_orphaned_servers
from teatree.utils.django_bootstrap import ensure_django

logger = logging.getLogger(__name__)

mcp_app = typer.Typer(
    name="mcp",
    no_args_is_help=True,
    help="MCP server exposing teatree's structured search and gate-preserving writes (stdio, or HTTPS with a sign-in).",
)


@mcp_app.command()
def serve(  # noqa: PLR0913  # gate-relax[complexity_suppression]: typer command: each param is one flag of the public ``t3 mcp serve``.
    *,
    read_only: Annotated[
        bool,
        typer.Option(
            READ_ONLY_ARG, help="Register only the read tools (what a headless phase without write access launches)."
        ),
    ] = False,
    allow_write: Annotated[
        list[str] | None,
        typer.Option(ALLOW_WRITE_ARG, help="A write tool a --read-only server still registers (repeatable)."),
    ] = None,
    withhold_write: Annotated[
        list[str] | None,
        typer.Option(
            WITHHOLD_WRITE_ARG, help="A write tool the server does not serve, whatever grants it (repeatable)."
        ),
    ] = None,
    interactive: Annotated[
        bool, typer.Option(INTERACTIVE_ARG, help="Join the live peer network as an operator session.")
    ] = False,
    colleague: Annotated[
        bool, typer.Option(COLLEAGUE_ARG, help="Serve every call as a colleague instead of an admin.")
    ] = False,
    as_owner: Annotated[
        bool, typer.Option(AS_OWNER_ARG, help="Ask for the calls to be the owner's, where this server may be theirs.")
    ] = False,
    http: Annotated[
        str,
        typer.Option(
            "--http",
            metavar="HOST:PORT",
            help=(
                "Serve Streamable HTTP on HOST:PORT, not stdio; sign-in: FACTORY_MCP_IAP_AUDIENCE, or "
                "FACTORY_MCP_OIDC_ISSUER and FACTORY_MCP_OIDC_AUDIENCE."
            ),
        ),
    ] = "",
) -> None:
    """Run the structured-search MCP server over stdio (blocks until stdin closes), or over HTTP behind a sign-in.

    Orphaned predecessors are reaped first, then the parent-death watchdog is armed so THIS
    server exits even when a leaked fd keeps its stdin from ever reaching EOF. See
    :mod:`teatree.mcp.serve_lifecycle`.
    """
    allowed_writes = frozenset(allow_write or ())
    withheld_writes = frozenset(withhold_write or ())
    if http:
        if interactive or colleague or as_owner or allowed_writes or withheld_writes:
            msg = (
                f"{INTERACTIVE_ARG}, {COLLEAGUE_ARG}, {AS_OWNER_ARG}, {ALLOW_WRITE_ARG} and {WITHHOLD_WRITE_ARG} "
                "are stdio flags; over http the signed-in person is the caller"
            )
            raise typer.BadParameter(msg)
        _serve_http(http, read_only=read_only)
        return
    reap_orphaned_servers()
    with parent_death_watch():
        _serve_stdio(
            read_only=read_only,
            allowed_writes=allowed_writes,
            withheld_writes=withheld_writes,
            mailbox=interactive,
            launch=StdioLaunch(colleague=colleague, as_owner=as_owner),
        )


def _serve_stdio(
    *,
    read_only: bool,
    allowed_writes: frozenset[str],
    withheld_writes: frozenset[str],
    mailbox: bool,
    launch: StdioLaunch,
) -> None:
    ensure_django()

    from teatree.cli.notion_mcp_seam import register as register_notion_seam
    from teatree.mcp.access import acting_as, local_caller
    from teatree.mcp.server import build_server

    register_notion_seam()
    try:
        lease = InteractiveMailboxLease.connect() if mailbox else None
    except NoLiveWorkerError as exc:
        logger.warning("Attended mailbox unavailable: %s", exc)
        lease = None
    with acting_as(local_caller(launch)):
        if lease is None:
            server = build_server(read_only=read_only, allowed_writes=allowed_writes)
            if withheld_writes:
                server.withhold(withheld_writes)
            server.run("stdio")
        else:
            with lease:
                client = MailboxClient(lease.socket_path, lease.token)
                server = build_server(read_only=read_only, allowed_writes=allowed_writes, mailbox_client=client)
                if withheld_writes:
                    server.withhold(withheld_writes)
                server.run("stdio")


def _serve_http(bind: str, *, read_only: bool) -> None:
    host, _, port = bind.rpartition(":")
    if not host or not port.isdigit():
        msg = f"{bind!r} is not HOST:PORT"
        raise typer.BadParameter(msg, param_hint="--http")
    ensure_django()

    from teatree.cli.notion_mcp_seam import register as register_notion_seam
    from teatree.mcp import http_transport
    from teatree.mcp.server import build_server
    from teatree.mcp.sign_in import verifier_from_environment

    try:
        verifier = verifier_from_environment()
    except ValueError as invalid:
        raise typer.BadParameter(str(invalid), param_hint="--http") from invalid
    register_notion_seam()
    http_transport.serve_http(
        build_server(read_only=read_only, over_network=True),
        verifier,
        host=host,
        port=int(port),
    )
