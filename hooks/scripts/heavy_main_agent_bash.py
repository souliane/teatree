"""Whether a foreground command of the main agent is long enough to hold its session up.

The main agent dispatches and decides; a test suite, a build or a dev server belongs in a sub-agent or in the
background. Nothing here refuses a command: a match is one trigger of the turn-budget nudge (``main_thread_budget``).
"""

import re

from hooks.scripts.orchestration_boundary_signals import (
    COMMAND_HEAD,
    PYTEST_VERB_RE,
    RUNNER_PREFIX,
    call_is_from_subagent,
    command_matches_non_pytest_heavy,
    heavy_command_is_help_only,
    heavy_command_text,
    pytest_command_is_targeted,
)

#: The tools the main agent coordinates with.
_ORCHESTRATION_TOOLS = {
    "Task",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskUpdate",
    "Agent",
    "SendMessage",
    "AskUserQuestion",
}

#: Anchored shapes of long commands: test runners, Django shells, builds, dev servers, browser tests,
#: installs, long sleeps and whole-tree sweeps. ``manage.py migrate`` is ``direct_command_guard``'s. Short bounded
#: commands (read-only git, a push, ``--help``) are left out on purpose, and a targeted ``pytest`` run is let through
#: by :func:`is_heavy_main_agent_bash`.
_HEAVY_BASH_RE = re.compile(
    r"(?:" + PYTEST_VERB_RE + r"|" + COMMAND_HEAD + RUNNER_PREFIX + r"(?:tox|webpack|make)(?![\w-])|"
    r"\bt3\s+\S+\s+(?:run|e2e|test)\b|"
    r"manage\.py\s+runserver|"
    r"manage\.py\s+(?:shell|shell_plus|dbshell)\b|"
    r"\bnx\s+(?:serve|run|e2e)\b|"
    r"docker\s+compose\s+(?:up|build)|"
    r"\bdocker\s+build\b|"
    r"(?:npx\s+)?playwright\s+test|"
    r"\bnpm\s+(?:run|install|ci)\b|"
    r"\b(?:pipenv|pip)\s+install\b|"
    r"\buv\s+sync\b|"
    r"vite\s+build|"
    r"\bcargo\s+(?:build|test)\b|"
    r"\bsleep\s+\d{2,}|"
    r"\bfind\s+\S+.*-exec\b|"
    r"\bls\s+-[a-zA-Z]*R[a-zA-Z]*\b"
    r")",
)


def is_orchestration_action(data: dict) -> bool:
    """True when the tool call is a sanctioned orchestration verb.

    Only the non-Bash orchestration surfaces are judged here; Bash is
    judged by :func:`is_heavy_main_agent_bash`.
    """
    tool_name = data.get("tool_name", "")
    if tool_name in _ORCHESTRATION_TOOLS:
        return True
    # MCP orchestration surfaces: Slack/messaging sends, GitHub/GitLab
    # *view*-class MCP reads. A conservative allow-list keeps the gate
    # from flagging the main agent's own coordination calls.
    return tool_name.startswith("mcp__") and (
        "send_message" in tool_name or tool_name.endswith(("_view", "_get", "_list", "_read")) or "_view_" in tool_name
    )


def is_heavy_main_agent_bash(data: dict) -> bool:
    """Whether a main-agent foreground ``Bash`` call matches the heavy list.

    A sanctioned orchestration verb, a sub-agent call, a ``run_in_background:
    true`` call, a bare ``--help``/``--version`` query and a TARGETED ``pytest``
    run with no other heavy arm are not heavy.
    """
    if is_orchestration_action(data) or call_is_from_subagent(data):
        return False
    tool_input = data.get("tool_input", {})
    command = tool_input.get("command")
    if tool_input.get("run_in_background") is True or not isinstance(command, str):
        return False
    scanned = heavy_command_text(command)
    if scanned is None:
        return True
    if not _HEAVY_BASH_RE.search(scanned) or heavy_command_is_help_only(scanned, _HEAVY_BASH_RE):
        return False
    return not (pytest_command_is_targeted(scanned) and not command_matches_non_pytest_heavy(scanned, _HEAVY_BASH_RE))
