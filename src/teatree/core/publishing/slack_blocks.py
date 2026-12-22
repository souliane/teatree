"""The Block Kit shapes the cards are built from, what a caller may hand the Slack egress, and every text it shows.

Only checkbox lists pass: sections (optionally with a checkboxes accessory), dividers, context lines, and action rows
holding nothing but checkboxes whose ``action_id`` starts ``checklist:``, the one interaction the listener routes.
Keys Slack adds when it echoes a message back on a click (``block_id``, ``verbatim``, ``emoji``) are accepted, so
the echoed blocks can be edited and sent again; any other key is refused, because it could carry a text no gate reads.
"""

import json
from pathlib import Path
from typing import NoReturn

from teatree.types import RawAPIDict

CHECKLIST_ACTION_PREFIX = "checklist:"
MAX_BLOCKS = 50
MAX_TEXT_CHARS = 3000
MAX_OPTION_TEXT_CHARS = 75
MAX_OPTION_VALUE_CHARS = 150
MAX_ACTION_ID_CHARS = 255
MAX_OPTIONS = 10
MAX_ELEMENTS = 10

BLOCKS_FILE_HELP = (
    "A JSON list of Block Kit blocks (a checkbox list) shown instead of --text, which stays the fallback."
)

_ECHOED = frozenset({"block_id", "verbatim", "emoji"})
_TEXT_TYPES = frozenset({"mrkdwn", "plain_text"})
_BLOCK_KEYS = {
    "section": frozenset({"type", "text", "accessory"}),
    "divider": frozenset({"type"}),
    "context": frozenset({"type", "elements"}),
    "actions": frozenset({"type", "elements"}),
}
_CHECKBOXES_KEYS = frozenset({"type", "action_id", "options", "initial_options"})
_OPTION_KEYS = frozenset({"text", "value", "description"})


def section(text: str) -> RawAPIDict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def context(text: str) -> RawAPIDict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


class BlocksRefusedError(ValueError):
    """The blocks are not a checkbox list Slack would accept; nothing was sent."""


def load_blocks_file(path: Path) -> list[RawAPIDict]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except OSError as unreadable:
        msg = f"{path} could not be read ({unreadable})"
        raise BlocksRefusedError(msg) from unreadable
    except json.JSONDecodeError as broken:
        msg = f"{path} is not JSON ({broken})"
        raise BlocksRefusedError(msg) from broken
    return checked_blocks(parsed)


def checked_blocks(blocks: object) -> list[RawAPIDict]:
    """*blocks* unchanged when every block is one this module allows and every text fits Slack's limit."""
    if not isinstance(blocks, list) or not blocks:
        _refuse("no blocks: a blocks file holds a non-empty JSON list")
    if len(blocks) > MAX_BLOCKS:
        _refuse(f"{len(blocks)} blocks: Slack takes at most {MAX_BLOCKS} blocks in one message")
    for block in blocks:
        _check_block(block)
    return blocks


def block_texts(blocks: list[RawAPIDict]) -> list[str]:
    """Every text a reader sees in *blocks*, any block type, in display order."""
    found: list[str] = []

    def collect(node: object) -> None:
        if isinstance(node, list):
            for child in node:
                collect(child)
        elif isinstance(node, dict):
            if node.get("type") in _TEXT_TYPES and isinstance(node.get("text"), str):
                found.append(node["text"])
                return
            for key, child in node.items():
                if key != "initial_options":
                    collect(child)

    collect(blocks)
    return found


def transmitted_strings(node: object) -> list[str]:
    """Every string *node* sends, shown or not: values, action ids, links and initial options included."""
    if isinstance(node, str):
        return [node]
    children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
    return [leaf for child in children for leaf in transmitted_strings(child)]


def scanned_text(text: str, blocks: list[RawAPIDict] | None) -> str:
    """The fallback *text* and every text inside *blocks*: what a gate reading a post must read."""
    return "\n".join([text, *block_texts(blocks or [])])


def is_checklist_click(payload: RawAPIDict) -> bool:
    actions = payload.get("actions")
    return isinstance(actions, list) and any(
        isinstance(action, dict) and str(action.get("action_id", "")).startswith(CHECKLIST_ACTION_PREFIX)
        for action in actions
    )


def blocks_kwarg(blocks: list[RawAPIDict] | None) -> dict[str, list[RawAPIDict]]:
    """``blocks=`` for a backend call only when there are blocks, so a backend that predates them keeps working."""
    return {"blocks": blocks} if blocks else {}


def _refuse(reason: str) -> NoReturn:
    raise BlocksRefusedError(reason)


def _dict(value: object, where: str) -> RawAPIDict:
    if not isinstance(value, dict):
        _refuse(f"{where} is not a JSON object")
    return value


def _check_keys(node: RawAPIDict, allowed: frozenset[str], where: str) -> None:
    if extra := sorted(set(node) - allowed - _ECHOED):
        _refuse(f"{where} carries {', '.join(map(repr, extra))}, which a checklist post does not allow")


def _check_block(raw: object) -> None:
    block = _dict(raw, "a block")
    kind = str(block.get("type"))
    if kind not in _BLOCK_KEYS:
        _refuse(f"block type {kind!r} is not allowed: only {', '.join(sorted(_BLOCK_KEYS))}")
    _check_keys(block, _BLOCK_KEYS[kind], f"a {kind} block")
    if kind == "section":
        _check_text(block.get("text"), MAX_TEXT_CHARS, "a section's text")
        if "accessory" in block:
            _check_checkboxes(block["accessory"])
    elif kind in {"context", "actions"}:
        elements = block.get("elements")
        if not isinstance(elements, list) or not elements or len(elements) > MAX_ELEMENTS:
            _refuse(f"a {kind} block holds 1 to {MAX_ELEMENTS} elements")
        for element in elements:
            if kind == "context":
                _check_text(element, MAX_TEXT_CHARS, "a context element")
            else:
                _check_checkboxes(element)


def _check_text(raw: object, limit: int, where: str) -> None:
    text = _dict(raw, where)
    _check_keys(text, frozenset({"type", "text"}), where)
    shown = text.get("text")
    if text.get("type") not in _TEXT_TYPES or not isinstance(shown, str) or not shown:
        _refuse(f"{where} must be a non-empty mrkdwn or plain_text text")
    if len(shown) > limit:
        _refuse(f"{where} is {len(shown)} characters; Slack takes at most {limit} characters")


def _check_checkboxes(raw: object) -> None:
    element = _dict(raw, "an element")
    if element.get("type") != "checkboxes":
        _refuse(f"element type {element.get('type')!r} is not allowed: only checkboxes")
    _check_keys(element, _CHECKBOXES_KEYS, "a checkboxes element")
    action_id = element.get("action_id")
    if not isinstance(action_id, str) or not action_id.startswith(CHECKLIST_ACTION_PREFIX):
        _refuse(f"checkboxes action_id {action_id!r} must start with {CHECKLIST_ACTION_PREFIX!r}")
    if len(action_id) > MAX_ACTION_ID_CHARS:
        _refuse(f"action_id {action_id[:40]!r} is longer than {MAX_ACTION_ID_CHARS} characters")
    options = element.get("options")
    if not isinstance(options, list) or not options or len(options) > MAX_OPTIONS:
        count = len(options) if isinstance(options, list) else 0
        _refuse(f"{count} checkbox options: Slack takes 1 to {MAX_OPTIONS} options per checkboxes element")
    for option in options:
        _check_option(option)
    ticked = element.get("initial_options", [])
    if not isinstance(ticked, list) or any(option not in options for option in ticked):
        _refuse("every initial_options entry must be one of the element's options, exactly")


def _check_option(raw: object) -> None:
    option = _dict(raw, "a checkbox option")
    _check_keys(option, _OPTION_KEYS, "a checkbox option")
    _check_text(option.get("text"), MAX_OPTION_TEXT_CHARS, "a checkbox option's text")
    if "description" in option:
        _check_text(option["description"], MAX_OPTION_TEXT_CHARS, "a checkbox option's description")
    value = option.get("value")
    if not isinstance(value, str) or not value or len(value) > MAX_OPTION_VALUE_CHARS:
        _refuse(f"a checkbox option's value must be a string of 1 to {MAX_OPTION_VALUE_CHARS} characters")
