"""The I/O of a resolved quote-scanner verdict.

This owns ONLY the ledger + stderr I/O for an already-resolved
:class:`~hooks.scripts.quote_verdict.QuoteVerdict` — the stderr warning + JSONL
ledger write on a warn-downgrade, or the ledger deny + the block MESSAGE on a
deny. It returns the block message (a plain ``str``) rather than denying
itself: ``quote_scanner_gate`` hands the message to ``emit_pretooluse_deny``, and
holds the ``sys.path`` bootstrap and the fail-open exception handler. The verdict
DECISION itself lives in the ``quote_verdict`` sibling.

Cold-import safe: the live PreToolUse hook is a bare ``python3`` subprocess with
no guarantee ``teatree`` is importable, so the module top imports only stdlib.
"""

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

    from hooks.scripts.quote_verdict import QuoteVerdict


def quote_scanner_high_block_message(
    quote_scanner: "ModuleType",
    messages: "ModuleType",
    tool_name: str,
    result: object,
    verdict: "QuoteVerdict",
) -> str | None:
    """Apply a resolved quote ``QuoteVerdict`` and return the deny message, or ``None``.

    ``None`` on a warn-downgrade (the publish proceeds after a stderr warning +
    ledger write); the block MESSAGE on a deny (after the ledger deny), which the
    caller hands to the ``emit_pretooluse_deny`` chokepoint.

    ``verdict.hint`` is the read-only scope diagnostic the resolver attached —
    it names WHY the gate scanned when the cause was the command's SHAPE (a
    chained publish) or an unresolvable destination rather than the body, and is
    empty whenever there is nothing to add.

    Detector and renderer are injected separately because they are separate modules
    (``teatree.hooks.quote_scanner`` / ``.quote_gate_messages``) and this one imports
    neither — the caller owns the ``sys.path`` bootstrap that makes them importable.
    """
    if verdict.warning is not None:
        sys.stderr.write(verdict.warning)
        quote_scanner.log_decision(tool_name=tool_name, decision=verdict.decision, result=result, override=False)
        return None
    quote_scanner.log_decision(tool_name=tool_name, decision="deny", result=result, override=False)
    slack_mcp = tool_name.startswith("mcp__") and "slack" in tool_name.lower()
    return messages.format_block_message(result, slack_mcp=slack_mcp) + verdict.hint
