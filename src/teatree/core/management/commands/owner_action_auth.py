"""Distinguish direct owner commands from agent-issued CLI calls."""

import os
import sys

from teatree.agents.claude_lane import is_human_driven_cli
from teatree.core.session_identity import runner_principal, session_id_from_env
from teatree.utils.agent_spawn_marker import is_dispatched_agent_process


def direct_owner_action() -> bool:
    return (
        sys.stdin.isatty()
        and not is_dispatched_agent_process()
        and session_id_from_env() is None
        and not os.environ.get("CODEX_THREAD_ID")
        and not os.environ.get("CLAUDECODE")
    )


class HumanSessionRefusedError(Exception):
    """The reason this process is not a person's own CLI session."""


def require_human_session() -> str:
    """The session id of a person's own CLI session; raises why this process is not one."""
    if is_dispatched_agent_process():
        reason = "a dispatched agent is not a human-driven session"
    elif runner_principal() is not None:
        reason = "the loop runner is not a human-driven session"
    elif not is_human_driven_cli():
        reason = "not a human-driven CLI session"
    elif (session_id := session_id_from_env()) is None:
        reason = "no session id reached this process"
    else:
        return session_id
    raise HumanSessionRefusedError(reason)
