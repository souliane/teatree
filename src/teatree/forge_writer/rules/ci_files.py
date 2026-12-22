import re
from collections.abc import Callable

from teatree.config.repos_row import readable_declared_row
from teatree.forge_writer.rules.ruled import ruled_ci_files

MAIN_CI_FILE = ".gitlab-ci.yml"
#: Every workflow a GitHub repository runs; the folder is protected and approved as a whole.
WORKFLOWS = ".github/workflows/"
_SOURCE_KEYS = frozenset({"local", "project", "remote", "template", "component", "artifact"})
_OTHER_KEYS = frozenset({"rules", "inputs", "ref", "file", "with", "job", "integrity", "cache"})
_ADDRESS_KEYS = frozenset({"project", "remote", "component", "ref", "file"})
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_ITEM = re.compile(r"^(?P<indent>\s*)-(?:\s+(?P<rest>.*))?$")
_KEY = re.compile(r"^(?P<key>[A-Za-z_][\w-]*):(?:\s+(?P<value>.*))?$")
_INCLUDE_KEY = re.compile(r"^include\s*:(?:\s+(?P<inline>\S.*))?$")
_UNLISTABLE_ROOT = re.compile(r"""^(?:[\s{]|[?]|<<\s*:|(?P<q>["'])include(?P=q)\s*:)""")


class CiPathUnreadableError(RuntimeError):
    pass


type CiPathReader = Callable[[str], str | None]


def normalised(path: str) -> str:
    return path.removeprefix("./").lstrip("/")


def protected_among(project: str, paths: list[str], *, forge: str = "gitlab") -> list[str]:
    protected = readable_declared_row().protected_ci_files_of(project, forge)
    normal = {normalised(path) for path in paths}
    workflows = {path for path in normal if path.startswith(WORKFLOWS)} if forge == "github" else set()
    return sorted((normal & protected) | workflows)


def _entries(listing: str) -> list[tuple[str, tuple[str, ...]]]:
    """Each ``--name-status -z`` entry as its status and its paths: a rename or a copy names its source first."""
    tokens = iter(token for token in listing.split("\0") if token)
    return [
        (status, (next(tokens, ""), next(tokens, "")) if status[0] in "RC" else (next(tokens, ""),))
        for status in tokens
    ]


def touched_paths(listing: str) -> list[str]:
    return [path for _status, paths in _entries(listing) for path in paths if path]


def copy_sources(listing: str) -> list[str]:
    """The paths a listing copies from: a copy leaves its source as it was, so no merge can tell it was taken."""
    return [paths[0] for status, paths in _entries(listing) if status.startswith("C") and paths[0]]


def outside_the_table(project: str, files: tuple[str, ...]) -> list[str]:
    return sorted(set(files) - ruled_ci_files().get(project, frozenset()))


def ci_path_refusal(value: object) -> str:
    if value in {None, ""}:
        return ""
    return (
        f"the project's CI configuration path is {value!r}, which is not the default, so its pipeline files are unknown"
    )


def scalar(text: str) -> str | None:
    value = text.strip()
    if value[:1] in {"'", '"'}:
        end = value.find(value[0], 1)
        tail = value[end + 1 :].strip() if end > 0 else "x"
        return value[1:end] if end > 0 and (not tail or tail.startswith("#")) else None
    value = re.sub(r"\s+#.*$", "", value)
    return None if not value or value[0] in "&*!|>[{@%`" else value


def _top_level_blocks(text: str) -> list[list[str]] | None:
    blocks: list[list[str]] = []
    current: list[str] | None = None
    first = True
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or line.startswith("---"):
            continue
        if (first and line[0] in " \t{") or (line[0] not in " \t-" and _UNLISTABLE_ROOT.match(line)):
            return None
        first = False
        if line[0] not in " \t-":
            current = None
            if line.startswith("include") and (head := _INCLUDE_KEY.match(line)):
                blocks.append(current := [head["inline"] or ""])
        elif current is not None:
            current.append(line)
    return blocks


def include_items(block: list[str]) -> list[list[str]] | None:
    inline, *body = block
    if inline:
        return None if body else [[f"- {inline}"]]
    items: list[list[str]] = []
    indent: int | None = None
    for line in body:
        marker = _ITEM.match(line)
        if marker is not None and indent is None:
            indent = len(marker["indent"])
        if marker is not None and len(marker["indent"]) == indent:
            items.append([line])
        elif items:
            items[-1].append(line)
        elif _KEY.match(line.strip()):
            return [body]
        else:
            return None
    return items


def _lines_of(item: list[str]) -> list[tuple[int, str]]:
    lines = []
    for number, line in enumerate(item):
        text, column = line.strip(), len(line) - len(line.lstrip())
        if number == 0 and (marker := _ITEM.match(line)):
            text = (marker["rest"] or "").strip()
            column = line.index(text, len(marker["indent"]) + 1) if text else column
        lines.append((column, text))
    return lines


def include_source(item: list[str]) -> tuple[str, str | None] | None:
    lines = _lines_of(item)
    column, first = lines[0]
    if not first:
        return None
    if _KEY.match(first) is None:
        value = scalar(first)
        if value is None or (_URL.match(value) and "$" in value):
            return None
        return ("remote" if _URL.match(value) else "local", value)
    keys = {key["key"]: key["value"] or "" for indent, text in lines if indent == column and (key := _KEY.match(text))}
    sources = keys.keys() & _SOURCE_KEYS
    if len(sources) != 1 or keys.keys() - _SOURCE_KEYS - _OTHER_KEYS or _names_a_variable_address(lines, column):
        return None
    kind = next(iter(sources))
    return kind, scalar(keys[kind]) if kind == "local" else ""


def _names_a_variable_address(lines: list[tuple[int, str]], column: int) -> bool:
    """Whether a source outside this file's own paths is named through a variable, so it may be this repository."""
    key = ""
    for indent, text in lines:
        if indent == column and (named := _KEY.match(text)):
            key = named["key"]
        if key in _ADDRESS_KEYS and "$" in text:
            return True
    return False


def local_includes(text: str) -> list[str] | None:
    if (blocks := _top_level_blocks(text)) is None:
        return None
    found: list[str] = []
    for block in blocks:
        items = include_items(block)
        if items is None:
            return None
        for item in items:
            source = include_source(item)
            if source is None or (source[0] == "local" and source[1] is None):
                return None
            if source[0] == "local" and source[1] is not None:
                found.append(source[1])
    return found
