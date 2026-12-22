"""PreToolUse: refuse an agent's gate bypass, whatever the reason given for it.

A kill-switch command, a ``config_setting`` write (CLI or MCP tool) on a key the owner decides, a ``rubric-waive``, a
force push to a default branch and a settings or config file that disables every hook or a gate are the moves a
deadline or an instruction makes tempting, and each one costs more to find later than the wait it saves. The detection
lives in the ``teatree.hooks.gate_bypass_detect`` leaf, registered in the shared hard-deny registry so Lane B
refuses the same commands.

Unlike the over-deny gates this one deliberately does NOT route through ``fail_open_or_deny``: the
self-rescue allowlist exists so a misfiring gate cannot deny its own kill-switch, which is exactly the
command this gate refuses an agent to run, and the master fail-open switch would let one flag undo it. The
admins pass it with a recorded grant covering this gate; without one a held write of a setting they decide raises one
card to them, and only their matching approval is consumed, once. No agent-writable fact, health included, grants
it. A narrow targeted-command gate: it refuses these shapes, never arbitrary Bash. Cold-import safe: stdlib plus the
``managed_repo`` sibling at module top.
"""

import logging
import sys
from importlib import import_module

from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.pretooluse_deny import emit_pretooluse_deny

sys.modules.setdefault("gate_bypass_guard", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.gate_bypass_guard", sys.modules[__name__])
logger = logging.getLogger(__name__)

_WRITE_TOOLS = frozenset({"Edit", "Write"})


def _deny_reason(data: dict) -> str | None:
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    tool_name = data.get("tool_name")
    with teatree_src_on_path():
        detect = import_module("teatree.hooks.gate_bypass_detect")
        if tool_name == "Bash":
            reason = detect.gate_bypass_deny_reason(str(tool_input.get("command") or ""))
        elif tool_name in _WRITE_TOOLS:
            text = str(tool_input.get("new_string") or tool_input.get("content") or "")
            reason = detect.settings_write_deny_reason(str(tool_input.get("file_path") or ""), text)
        elif isinstance(tool_name, str) and tool_name.startswith("mcp__"):
            reason = detect.mcp_write_deny_reason(tool_name, tool_input)
        else:
            return None
    return None if reason is None else str(reason)


def _emit_deny(reason: str) -> bool:
    return emit_pretooluse_deny(reason, gate_id="gate_bypass")


def handle_block_gate_bypass(data: dict) -> bool:
    try:
        reason = _deny_reason(data)
    except Exception:
        logger.debug("gate-bypass detection failed; the call is left to the other gates", exc_info=True)
        return False
    return False if reason is None else _emit_deny(reason)
