"""Native mailbox tools for a task-owned Lane B identity."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated

from pydantic import Field
from pydantic_ai.toolsets.function import FunctionToolset

from teatree.agents.coordinator_escalation import ESCALATE, escalate
from teatree.agents.live_mailbox_client import MailboxClient, MailboxError
from teatree.core.answering.escalation import EscalationRefusedError
from teatree.core.mcp_registration import allowed_writes_of
from teatree.core.modelkit.phase_tools import PEER_WRITES


async def _result(request: Awaitable[object]) -> object:
    try:
        return await request
    except (MailboxError, EscalationRefusedError) as exc:
        return {"error": str(exc)}


def build_mailbox_toolset(client: MailboxClient, serve_flags: Sequence[str]) -> FunctionToolset[None]:
    """The mailbox tools teatree's server launched with *serve_flags* would register, and no other."""
    writes = allowed_writes_of(serve_flags)
    toolset: FunctionToolset[None] = FunctionToolset(
        instructions=(
            "A mailbox receipt is acceptance, not obedience. "
            "After not_accepted_in_time, retry with the same key; a new key sends a second copy."
        )
    )
    reads = {"agent_mailbox_self", "agent_mailbox_peers"}
    names = {*reads, *(PEER_WRITES if writes is None else writes)}

    async def self_identity() -> object:
        """This task's own address and harness, the address a peer replies to."""
        return await _result(client.self_identity())

    async def peers() -> object:
        """List live TeaTree tasks on this host."""
        return await _result(client.peers())

    async def send(
        to: str,
        text: str,
        key: Annotated[str, Field(description="Reuse the same key on retries to avoid duplicate messages.")],
    ) -> object:
        """Send a keyed message to one peer and await its receipt for at most 20 seconds."""
        return await _result(client.send(to, text, key))

    async def inbox(after_id: int = 0, limit: int = 50) -> object:
        """Read and acknowledge messages addressed to this task."""
        return await _result(client.inbox(after_id=after_id, limit=limit))

    async def wait(after_id: int = 0, timeout_seconds: float = 20) -> object:
        """Wait briefly for mail and acknowledge what is returned."""
        return await _result(client.wait(after_id=after_id, timeout_seconds=timeout_seconds))

    async def escalate_to_coordinator(kind: str, message: str) -> object:
        """Ask the coordinator for help: one internal request that waits for an answer, then may reach the owner.

        kind is internal, or the decision needed: credentials, money_or_plan, public_post, irreversible,
        architecture, product_scope. message is the one question in plain words. A repeat returns the same request.
        """
        return await _result(escalate(client, kind=kind, message=message))

    functions: dict[str, Callable[..., Awaitable[object]]] = {
        "agent_mailbox_self": self_identity,
        "agent_mailbox_peers": peers,
        "agent_mailbox_send": send,
        "agent_mailbox_inbox": inbox,
        "agent_mailbox_wait": wait,
        ESCALATE: escalate_to_coordinator,
    }
    for name, function in functions.items():
        if name in names:
            toolset.add_function(function, takes_ctx=False, name=name)
    return toolset
