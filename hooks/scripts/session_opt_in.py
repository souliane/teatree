"""Whether the plugin acts in this session: always in the factory's Agent-SDK lane, elsewhere only once opted in.

An attended Claude Code session opts in by loading ``/t3:interactive`` (the Skill tool call,
``InstructionsLoaded`` naming it, or a typed prompt that starts with the command).
Until then every teatree hook is inert there: no deny, no warning, no
context, no state written. No other skill and no repository opts a session in.

Stdlib only, so every hook process asks the same question without Django.
"""

import json
import re
from collections.abc import Iterable

from hooks.scripts.session_lane import LANE_SDK, session_lane
from hooks.scripts.state_files import hook_state_dir

OPT_IN_SKILLS = frozenset({"t3:interactive", "interactive"})
OPT_IN_MARKER = "teatree-active"
_EXPANDED_COMMAND = re.compile(r"\s*<command-message>[^<]*</command-message>\s*<command-name>([^<]*)</command-name>")


def opted_in(session_id: str) -> bool:
    return bool(session_id) and (hook_state_dir() / f"{session_id}.{OPT_IN_MARKER}").is_file()


def factory_lane() -> bool:
    return session_lane() == LANE_SDK


def plugin_on(session_id: str) -> bool:
    return factory_lane() or opted_in(session_id)


def plugin_on_for_payload(raw: str) -> bool:
    try:
        payload = json.loads(raw)
    except ValueError:
        return factory_lane()
    session_id = payload.get("session_id") if isinstance(payload, dict) else None
    return plugin_on(session_id if isinstance(session_id, str) else "")


def attended_on_for_payload(raw: str) -> bool:
    return not factory_lane() and plugin_on_for_payload(raw)


def opt_in_requested(event: str, data: dict) -> bool:
    if event == "PostToolUse" and data.get("tool_name") == "Skill":
        tool_input = data.get("tool_input")
        return _names_opt_in_skill([tool_input.get("skill")] if isinstance(tool_input, dict) else [])
    if event == "InstructionsLoaded":
        skills = data.get("skills")
        names = (s.get("name") if isinstance(s, dict) else s for s in skills) if isinstance(skills, list) else ()
        return _names_opt_in_skill(names)
    return False


def typed_opt_in(prompt: object) -> bool:
    """Whether a submitted prompt starts with ``/t3:interactive`` (or ``/interactive``), typed or expanded."""
    if not isinstance(prompt, str):
        return False
    expanded = _EXPANDED_COMMAND.match(prompt)
    words = [expanded.group(1)] if expanded else prompt.split(maxsplit=1)[:1]
    return bool(words) and words[0].startswith("/") and _names_opt_in_skill(words)


def router_on(event: str, data: dict) -> bool:
    """Opt the session in when this event loads ``/t3:interactive``, then answer whether the router acts."""
    session_id = data.get("session_id", "")
    if plugin_on(session_id):
        return True
    if not opt_in_requested(event, data):
        return False
    from hooks.scripts.engagement import engage

    engage(session_id)
    return opted_in(session_id)


def _names_opt_in_skill(names: Iterable[object]) -> bool:
    return any(isinstance(name, str) and name.strip().lstrip("/") in OPT_IN_SKILLS for name in names)
