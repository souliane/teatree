"""The id a dream snippet's path stands for, so a finding points at its source without carrying a word of it."""

from collections.abc import Iterable
from pathlib import PurePosixPath

CARD_SOURCE_ROOT = "slack-card"
DM_SOURCE_ROOT = "slack-dm"

_SUFFIX_LABELS = {".output": "task output", ".jsonl": "session"}


def _label(where: PurePosixPath) -> str:
    if where.parts[:1] == (CARD_SOURCE_ROOT,):
        return "card"
    if where.parts[:1] == (DM_SOURCE_ROOT,):
        return "direct messages of"
    if where.parent.name == "memory":
        return "memory"
    if "subagents" in where.parts:
        return "sub-agent"
    return _SUFFIX_LABELS.get(where.suffix, "")


def source_reference(path: str) -> str:
    where = PurePosixPath(path)
    label = _label(where)
    return f"{label} {where.stem}" if label else where.stem or path


def source_references(paths: Iterable[str]) -> str:
    return ", ".join(dict.fromkeys(source_reference(path) for path in paths if path.strip()))
