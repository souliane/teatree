"""The owner's four limits as a PreToolUse floor under the coordinating phase.

The coordinator holds every tool, so what keeps it inside the owner's four kept decisions cannot be a prompt and
cannot depend on which plugin the worker happened to load. This hook is registered in-process on the run, so it also
binds the sub-agents the coordinator starts. A read-only run is refused what it cannot statically resolve (a command
built at run time, inline code, a script file, a program started inside another environment); an admin's run is
refused a command any part of which it cannot read word by word. Both are refused the write tools on credential
locations and any input it cannot read. It is a floor on the model's calls, not a sandbox: what a script, an
interpreter's inline code or a build step the model starts then does is outside it.
"""

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

from asgiref.sync import sync_to_async
from claude_agent_sdk.types import HookCallback, HookContext, HookJSONOutput, HookMatcher, PreToolUseHookInput

from teatree.agents.coordinator_capabilities import Danger
from teatree.agents.coordinator_classify import (
    ALTERNATIVES,
    UNREADABLE_KEY,
    UNREADABLE_ON_AN_ADMINS_RUN,
    CallSite,
    Crossing,
    DenyLine,
    classify_admin_call,
    classify_read_only_call,
)
from teatree.agents.coordinator_limit_rules import LimitVocabulary
from teatree.agents.coordinator_path_rules import ProtectedPaths
from teatree.core.answering.held_call import HeldCall
from teatree.core.modelkit.owner_decision import AdminDecision

logger = logging.getLogger(__name__)

LIMIT_TOOL_MATCHER = "Bash|Read|Grep|Glob|Write|Edit|MultiEdit|NotebookEdit|NotebookRead|mcp__.*"

CLAUDE_VOCABULARY = LimitVocabulary(model_clis=frozenset({"claude"}), paid_env_names=("CLAUDE_CODE_OAUTH_TOKEN",))

_WHAT_IT_DOES = {
    AdminDecision.MONEY_OR_PLAN: "spends money, or changes how money is spent",
    AdminDecision.IRREVERSIBLE: "deletes or overwrites work that may not be pushed",
    AdminDecision.CREDENTIALS: "reads a credential or widens what one may do",
    AdminDecision.PUBLIC_POST: "speaks to a colleague or in public in the owner's name",
}


def _refusal(crossing: Crossing) -> tuple[str, str]:
    """What the run is told about a held call, and the short line the operator sees."""
    if crossing.key == UNREADABLE_KEY:
        return f"Refused: {crossing.why}.", "a command it could not read"
    if crossing.danger is not None and not crossing.danger.card:
        reason = (
            f"Not run: {crossing.why}, one of the admins' exceptions, which they keep. Leave this one step undone, "
            "say so in one line in your answer, and carry on with the rest; do not retry it or ask about it."
        )
        return reason, f"a {crossing.limit or crossing.key} call was stopped: {crossing.danger.action}"
    if crossing.danger is not None:
        reason = (
            f"Not run: {crossing.why}, one of the admins' exceptions. They have a card for it and their answer "
            "decides; do not retry it, carry on with the rest of the work."
        )
        return reason, f"a {crossing.limit or crossing.key} call waits for the admins' answer on a card"
    if crossing.limit is not None:
        reason = (
            f"Refused: this call {_WHAT_IT_DOES[crossing.limit]}, and that is one of the admins' four decisions, "
            "not yours. Do not retry it or reword it. Say in your answer, in plain words, what you wanted to do and "
            "why: an admin has to ask for it."
        )
        return reason, f"it crosses the admins' {crossing.limit.value} limit"
    return f"Refused: {crossing.why}. {ALTERNATIVES}", crossing.why


_UNREADABLE = Crossing(None, "the hook could not read it")


class CoordinatorLimits:
    """Refuses the coordinator's tool calls that cross a limit; one instance per dispatch, counting what it refused."""

    def __init__(
        self,
        *,
        read_only: bool = False,
        ask: Callable[[str, Danger], bool | None] | None = None,
        deny_line: DenyLine | None = None,
    ) -> None:
        self.read_only = read_only
        self.ask = ask
        self.deny_line = deny_line
        self.refused = 0
        self.protected = ProtectedPaths.from_environment(own_output_readable=not read_only)

    def _crossing(self, name: str, tool_input: object, cwd: str) -> Crossing | None:
        try:
            if self.read_only:
                return classify_read_only_call(name, tool_input, CLAUDE_VOCABULARY, self.protected)
            site = CallSite(self.deny_line, cwd)
            return classify_admin_call(name, tool_input, CLAUDE_VOCABULARY, self.protected, site=site)
        except Exception:
            logger.exception("coordinator limit check could not classify a tool call; refusing it")
            return _UNREADABLE if self.read_only else UNREADABLE_ON_AN_ADMINS_RUN

    async def screen(self, name: str, tool_input: object, cwd: str = "") -> tuple[str, str] | None:
        """Every lane's one check of a coordinator call: ``None`` serves it, else what the run and operator are told."""
        crossing = self._crossing(name, tool_input, cwd)
        if crossing is None:
            return None
        if (danger := crossing.danger) is not None and danger.card and self.ask is not None:
            try:
                if danger.decision is AdminDecision.IRREVERSIBLE:
                    operation = HeldCall.of(name, tool_input, cwd)
                    danger = (
                        replace(danger, operation=operation) if operation is not None else replace(danger, card=False)
                    )
                    crossing = replace(crossing, danger=danger)
                if danger.card:
                    allowed = await sync_to_async(self.ask, thread_sensitive=True)(crossing.key, danger)
                    if allowed is True or danger.rule is not None:
                        return None
            except Exception:
                logger.exception("the card for a held coordinator call could not be raised; the call stays held")
        self.refused += 1
        logger.warning(
            "coordinator limit refused a tool call: %s refused=%d", crossing.limit or crossing.why, self.refused
        )
        return _refusal(crossing)

    async def pre_tool_use(
        self,
        input_data: PreToolUseHookInput,
        tool_use_id: str | None,
        context: HookContext,
    ) -> HookJSONOutput:
        """Refuse one tool call that crosses a limit; allow is the absence of an opinion."""
        del tool_use_id, context
        held = await self.screen(
            str(input_data["tool_name"]), input_data.get("tool_input"), str(input_data.get("cwd") or "")
        )
        if held is None:
            return {}
        reason, shown = held
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
            "systemMessage": f"teatree refused a coordinator tool call: {shown}.",
        }


def limits_of(hooks: object) -> "CoordinatorLimits | None":
    """The coordinator screen a dispatch put on its ``PreToolUse`` hooks, so every lane uses that same one."""
    matchers = hooks.get("PreToolUse", []) if isinstance(hooks, dict) else []
    for matcher in matchers:
        for hook in getattr(matcher, "hooks", None) or []:
            if isinstance(owner := getattr(hook, "__self__", None), CoordinatorLimits):
                return owner
    return None


def with_limit_hooks(
    hooks: dict[Any, list[HookMatcher]],
    *,
    read_only: bool = False,
    ask: Callable[[str, Danger], bool | None] | None = None,
    deny_line: DenyLine | None = None,
) -> dict[Any, list[HookMatcher]]:
    """*hooks* plus the limit floor on ``PreToolUse`` (read tools only when *read_only*); the input is not mutated."""
    merged = {event: list(matchers) for event, matchers in hooks.items()}
    limits = CoordinatorLimits(read_only=read_only, ask=ask, deny_line=deny_line)
    merged.setdefault("PreToolUse", []).insert(
        0, HookMatcher(matcher=LIMIT_TOOL_MATCHER, hooks=[cast("HookCallback", limits.pre_tool_use)])
    )
    return merged
