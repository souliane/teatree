"""The checkout read jail on a Claude Agent SDK run: a hook where the runtime takes one, else no read tools."""

from typing import Any, cast

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import HookCallback, HookContext, HookJSONOutput, HookMatcher, PreToolUseHookInput

from teatree.agents.checkout_read_jail import JAILED_PHASES, READ_TOOLS, CheckoutReadJail
from teatree.core.modelkit.phases import normalize_phase


class CheckoutReadHook:
    """Denies a read tool call before it runs when *jail* refuses it."""

    def __init__(self, jail: CheckoutReadJail) -> None:
        self.jail = jail

    async def pre_tool_use(
        self, input_data: PreToolUseHookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        del tool_use_id, context
        tool = input_data["tool_name"]
        if tool not in READ_TOOLS or not (why := self.jail.refusal(tool, input_data["tool_input"])):
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"Reading refused: {why}. Use the facts in the task message.",
            }
        }

    def matcher(self) -> HookMatcher:
        return HookMatcher(matcher="|".join(READ_TOOLS), hooks=[cast("HookCallback", self.pre_tool_use)])


def arm_checkout_read_jail(phase: str, options: ClaudeAgentOptions, *, takes_hooks: bool) -> None:
    """Confine a jailed phase's reads to ``options.cwd``: a hook where the runtime takes one, else no read tools."""
    if normalize_phase(phase) not in JAILED_PHASES:
        return
    if takes_hooks:
        hooks: dict[Any, list[HookMatcher]] = dict(options.hooks or {})
        hook = CheckoutReadHook(CheckoutReadJail(str(options.cwd or "") or None))
        hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), hook.matcher()]
        options.hooks = hooks
        return
    options.disallowed_tools = sorted({*options.disallowed_tools, *READ_TOOLS})


__all__ = ["CheckoutReadHook", "arm_checkout_read_jail"]
