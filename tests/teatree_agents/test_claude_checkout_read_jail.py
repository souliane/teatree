"""A Claude run of the check before asking has the checkout read jail armed: a hook, or no read tool at all."""

import asyncio
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.checkout_read_jail import READ_TOOLS
from teatree.agents.claude_checkout_read_jail import arm_checkout_read_jail
from teatree.core.modelkit.phases import TICKET_ASSESSING_PHASE


class TestTheJailIsArmed:
    def test_a_runtime_with_hooks_has_an_outside_read_refused_before_it_runs(self, tmp_path: Path) -> None:
        options = ClaudeAgentOptions(cwd=str(tmp_path))

        arm_checkout_read_jail(TICKET_ASSESSING_PHASE, options, takes_hooks=True)

        [matcher] = options.hooks["PreToolUse"]
        hook = matcher.hooks[0]
        outside = {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}}
        inside = {"tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "src" / "login.py")}}
        denied = asyncio.run(hook(outside, None, {"signal": None}))
        assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert asyncio.run(hook(inside, None, {"signal": None})) == {}

    def test_a_runtime_without_hooks_gets_no_read_tool(self, tmp_path: Path) -> None:
        options = ClaudeAgentOptions(cwd=str(tmp_path), disallowed_tools=["AskUserQuestion"])

        arm_checkout_read_jail(TICKET_ASSESSING_PHASE, options, takes_hooks=False)

        assert set(READ_TOOLS) <= set(options.disallowed_tools)
        assert "AskUserQuestion" in options.disallowed_tools

    def test_another_phase_is_left_as_it_was(self, tmp_path: Path) -> None:
        options = ClaudeAgentOptions(cwd=str(tmp_path))

        arm_checkout_read_jail("reviewing", options, takes_hooks=True)

        assert not options.hooks
        assert not options.disallowed_tools
