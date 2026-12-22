"""Compare complete ordered Notion block trees across the write/read boundary."""

import dataclasses
import difflib
import json

from teatree.types import RawAPIDict


def section_block_content(value: object) -> object:
    """Drop derived span fields and API defaults while retaining writable content."""
    if isinstance(value, list):
        return [section_block_content(item) for item in value]
    if not isinstance(value, dict):
        return value
    content: RawAPIDict = dict(value)
    if isinstance(content.get("type"), str) and content["type"] in {"text", "mention", "equation"}:
        content.pop("href", None)
        content.pop("plain_text", None)
        annotations = content.pop("annotations", None)
        if isinstance(annotations, dict):
            styles = {k: v for k, v in annotations.items() if v is not False and (k, v) != ("color", "default")}
            if styles:
                content["annotations"] = styles
    defaults = {"link": None, "color": "default", "caption": [], "children": [], "is_toggleable": False}
    return {k: section_block_content(v) for k, v in content.items() if k not in defaults or v != defaults[k]}


@dataclasses.dataclass(frozen=True)
class BlockAlignment:
    original: list[RawAPIDict]
    desired: list[RawAPIDict]
    positions: list[int | None]


def align_section_blocks(existing: list[RawAPIDict], desired: list[RawAPIDict]) -> BlockAlignment:
    """Match unchanged trees in order, then pair editable blocks in each unmatched gap."""

    def keys(blocks: list[RawAPIDict]) -> list[str]:
        return [json.dumps(section_block_content(block), sort_keys=True) for block in blocks]

    alignment: list[int | None] = [None] * len(desired)
    for tag, start, end, dest, stop in difflib.SequenceMatcher(
        None, keys(existing), keys(desired), autojunk=False
    ).get_opcodes():
        for old, new in zip(range(start, end), range(dest, stop), strict=False):
            if tag == "equal" or _can_patch(existing[old], desired[new]):
                alignment[new] = old
    return BlockAlignment(existing, desired, alignment)


def _can_patch(original: RawAPIDict, desired: RawAPIDict) -> bool:
    kind = str(original["type"])
    before, after = original[kind], desired.get(kind)
    return (
        desired["type"] == kind
        and isinstance(before, dict)
        and isinstance(after, dict)
        and (
            "rich_text" in after
            or kind == "table_row"
            or (kind == "table" and before.get("table_width") == after.get("table_width"))
        )
    )
