"""Argument parsing for the hook router entry point."""

import argparse
import json
import sys
from collections.abc import Mapping
from importlib import import_module

from hooks.scripts.pretooluse_deny import fail_open_or_deny
from hooks.scripts.teatree_src import teatree_src_on_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unified hook router")
    parser.add_argument("--event", required=True, help="Hook event name")
    return parser.parse_args()


def read_input() -> dict:
    try:
        return json.loads(sys.stdin.read())
    except (json.JSONDecodeError, OSError):
        return {}


def handle_refuse_unreadable_command(data: dict) -> bool:
    """Refuse a Bash command the shell reader cannot read, since no gate after this one could judge it."""
    if not (reason := unreadable_command(data)):
        return False
    return fail_open_or_deny(data, reason, gate_id="unreadable_command")


def unreadable_command(data: Mapping[str, object]) -> str:
    if data.get("tool_name") != "Bash":
        return ""
    payload = data.get("tool_input")
    command = payload.get("command") if isinstance(payload, Mapping) else None
    if not isinstance(command, str):
        return "Unreadable shell command: expected command text"
    try:
        with teatree_src_on_path():
            reader = import_module("teatree.hooks._shell_lexer")
    except (ImportError, SyntaxError):
        return "Unreadable shell command: the shell reader could not be loaded"
    reason: str = reader.unreadable_reason(command)
    return reason
