import re
import tomllib
from collections.abc import Mapping, Sequence
from typing import cast

from teatree.quality.docs_map import MAP_PATH, Finding, safe_path

DOCS_REFRESH_BRANCH_PREFIX = "docs-refresh/"
MAX_REFRESH_PAGES = 5
_CHARTER = "docs/BLUEPRINT.md"
_GENERATED = re.compile(r"<!-- BEGIN GENERATED: ([\w-]+) -->.*?<!-- END GENERATED: \1 -->", re.DOTALL)


def writable_refresh_page(path: str) -> bool:
    return (
        safe_path(path)
        and path != _CHARTER
        and path.startswith("docs/")
        and not path.startswith("docs/generated/")
        and path.endswith(".md")
    )


def selection_from_batch(batch: object) -> tuple[tuple[str, ...], str]:
    if not isinstance(batch, dict) or type(batch.get("version")) is not int or batch.get("version") != 1:
        message = "missing or unsupported documentation refresh batch"
        raise ValueError(message)
    base = batch.get("main_sha")
    pages = batch.get("pages")
    if not isinstance(base, str) or re.fullmatch(r"[0-9a-f]{40}", base) is None:
        message = "invalid refresh main base"
        raise ValueError(message)
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_REFRESH_PAGES:
        message = "invalid refresh page selection"
        raise ValueError(message)
    selected = []
    for entry in pages:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            message = "invalid selected refresh entry"
            raise TypeError(message)
        path = entry["path"]
        if not writable_refresh_page(path):
            message = "unsafe selected refresh page"
            raise ValueError(message)
        if not isinstance(entry.get("map_entry"), dict) or entry["map_entry"].get("path") != path:
            message = "selected refresh map entry does not match its page"
            raise ValueError(message)
        selected.append(path)
    if len(set(selected)) != len(selected):
        message = "duplicate selected refresh page"
        raise ValueError(message)
    return tuple(cast("list[str]", selected)), base


def check_refresh_scope(
    before: Mapping[str, str], after: Mapping[str, str], selected: Sequence[str], *, reviewed_base: str | None = None
) -> list[Finding]:
    allowed = frozenset(selected)
    if not allowed or any(not writable_refresh_page(path) for path in allowed):
        return [Finding(MAP_PATH, "scope", "invalid or empty selected page set")]
    findings = []
    for path in before.keys() | after.keys():
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if path == MAP_PATH and old is not None and new is not None:
            findings.extend(_check_map_edits(old, new, allowed, reviewed_base))
        elif path not in allowed or old is None or new is None:
            findings.append(Finding(path, "scope", "edit is outside the selected existing pages"))
        elif re.findall(r"<!-- (?:BEGIN|END) GENERATED: [^>]+ -->", old) != re.findall(
            r"<!-- (?:BEGIN|END) GENERATED: [^>]+ -->", new
        ):
            findings.append(Finding(path, "scope", "generated marker set changed"))
        elif [match[0] for match in _GENERATED.finditer(old)] != [match[0] for match in _GENERATED.finditer(new)]:
            findings.append(Finding(path, "scope", "generated content changed"))
    return findings


def _check_map_edits(old: str, new: str, allowed: frozenset[str], reviewed_base: str | None) -> list[Finding]:
    original, edited = tomllib.loads(old), tomllib.loads(new)
    stamps = {page.get("path"): page.get("reviewed_at") for page in original.get("page", [])}
    for page in edited.get("page", []):
        if (
            page.get("path") in allowed
            and page.get("reviewed_at") != stamps.get(page["path"])
            and (reviewed_base is None or page.get("reviewed_at") != reviewed_base)
        ):
            return [Finding(MAP_PATH, "scope", "review stamp must equal the recorded batch base")]
    for data in (original, edited):
        for page in data.get("page", []):
            if page.get("path") in allowed:
                page.pop("reviewed_at", None)
    if original != edited:
        return [Finding(MAP_PATH, "scope", "only selected review stamps may change")]
    return []
