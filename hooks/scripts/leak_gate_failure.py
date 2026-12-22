"""What the router does when a gate itself fails: a public-surface leak gate refuses the call, any other lets it run.

A leak gate that failed read nothing, so nobody can say the call publishes no private text (``hooks/CLAUDE.md``). An
installation whose gate cannot be imported is let through: there every call would be refused, the repair included.
"""

from hooks.scripts.pretooluse_deny import emit_pretooluse_deny

_LEAK_GATES: frozenset[str] = frozenset(
    {
        "handle_block_ai_signature",
        "handle_block_secret_in_publish",
        "handle_dispatch_prompt_quote_scanner",
        "handle_quote_scanner_pretool",
    }
)

_UNREAD_DENY = (
    "BLOCKED: {gate} could not read this call ({error}), so whether it publishes a private text is unknown. "
    "Split the command or shorten the text, and run it again."
)


def refuses_unread(handler: str, error: Exception) -> bool:
    if handler not in _LEAK_GATES or isinstance(error, ImportError):
        return False
    reason = _UNREAD_DENY.format(gate=handler, error=type(error).__name__)
    return emit_pretooluse_deny(reason, gate_id="leak_gate_unread")
