"""Every file the pipelines of a commit read, and the digest of their content an approval covers."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass

from teatree.config.repos_row import RemoteRepository, readable_declared_row
from teatree.forge_writer.rules.ci_files import (
    MAIN_CI_FILE,
    WORKFLOWS,
    include_items,
    include_source,
    local_includes,
    normalised,
    scalar,
)
from teatree.forge_writer.rules.ruled import ruled_ci_files
from teatree.utils.default_tip import GitRun

MAX_CLOSURE_FILES = 64
_GLOB_OR_VARIABLE = re.compile(r"[*?\[\]{}$]")
_TRIGGER_KEY = re.compile(r"^(?P<indent>\s+)trigger\s*:(?:\s+(?P<inline>.*))?$")
_ANY_TRIGGER_KEY = re.compile(r"""(?<![\w-])["']?trigger["']?\s*:(?=\s|$)""")
_TRIGGER_CHILD_KEY = re.compile(r"""^(?P<q>["']?)(?P<key>[A-Za-z_][\w-]*)(?P=q)\s*:(?:\s+(?P<inline>.*))?$""")
_TRIGGER_KEYS = frozenset({"include", "project", "branch", "strategy", "forward"})

type FileReader = Callable[[str], str | None]


@dataclass(frozen=True, slots=True)
class IncludeClosure:
    files: tuple[str, ...]
    refusal: str


def include_closure(read: FileReader, entry: str = MAIN_CI_FILE) -> IncludeClosure:
    seen: list[str] = []
    pending = [entry]
    while pending:
        path = normalised(pending.pop(0))
        if path in seen:
            continue
        if len(seen) >= MAX_CLOSURE_FILES:
            return IncludeClosure(tuple(seen), f"the CI files include more than {MAX_CLOSURE_FILES} files")
        text = read(path)
        if text is None:
            return IncludeClosure(tuple(seen), f"{path} cannot be read on the default branch")
        seen.append(path)
        names = local_includes(text)
        if names is None:
            return IncludeClosure(tuple(seen), f"the include section of {path} has a form the rules cannot read")
        if wild := next((name for name in names if _GLOB_OR_VARIABLE.search(name)), ""):
            return IncludeClosure(
                tuple(seen), f"{path} includes {wild}, a wildcard or variable path the rules cannot list"
            )
        pending.extend(names)
    return IncludeClosure(tuple(seen), "")


def _indented_after(lines: list[str], index: int, indent: int) -> list[str]:
    body: list[str] = []
    for line in lines[index + 1 :]:
        if line.strip() and not line.lstrip().startswith("#") and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return body


def _without_comment(text: str) -> str:
    return re.sub(r"(?:^|\s+)#.*$", "", text).strip()


def _width(line: str) -> int:
    return len(line) - len(line.lstrip())


def _trigger_block(body: list[str]) -> list[str] | None:
    """The local files a ``trigger:`` block includes; ``None`` for any key or form the rules do not know."""
    content = [line for line in body if line.strip() and not line.lstrip().startswith("#")]
    if not content:
        return None
    indent = _width(content[0])
    found: list[str] = []
    for offset, line in enumerate(body):
        if not line.strip() or line.lstrip().startswith("#") or _width(line) != indent:
            continue
        key = _TRIGGER_CHILD_KEY.match(line.strip())
        if key is None or key["key"] not in _TRIGGER_KEYS:
            return None
        if key["key"] != "include":
            continue
        items = include_items([_without_comment(key["inline"] or ""), *_indented_after(body, offset, indent)])
        sources = [include_source(item) for item in items or []]
        if items is None or any(source is None or source[0] == "artifact" for source in sources):
            return None
        found.extend(source[1] or "" for source in sources if source is not None and source[0] == "local")
    return found


def trigger_includes(text: str) -> list[str] | None:
    """The local files the child pipelines of *text* run; ``None`` when one cannot be listed."""
    lines = text.splitlines()
    found: list[str] = []
    for number, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        if (trigger := _TRIGGER_KEY.match(line)) is None:
            if _ANY_TRIGGER_KEY.search(line):
                return None
            continue
        if inline := _without_comment(trigger["inline"] or ""):
            if scalar(inline) is None:
                return None
            continue
        if (children := _trigger_block(_indented_after(lines, number, _width(line)))) is None:
            return None
        found.extend(children)
    return None if any(not name or _GLOB_OR_VARIABLE.search(name) for name in found) else found


def default_branch_files(read: FileReader, project: str) -> IncludeClosure:
    """The CI files of a default branch, which must hold its main CI file to be judged at all."""
    if read(MAIN_CI_FILE) is None:
        return IncludeClosure((), f"{MAIN_CI_FILE} cannot be read on the default branch")
    return definition_files(read, project)


def definition_files(read: FileReader, project: str, *, forge: str = "gitlab") -> IncludeClosure:
    """Every file the pipelines of a commit read: its include closure, its child pipelines', and the protected list."""
    if forge == "github":
        declared = readable_declared_row().protected_ci_files_of(project, forge)
        return IncludeClosure(tuple(sorted({WORKFLOWS, *declared})), "")
    files: list[str] = []
    pending = [MAIN_CI_FILE] if read(MAIN_CI_FILE) is not None else []
    while pending:
        closure = include_closure(read, pending.pop(0))
        if closure.refusal:
            return closure
        for path in closure.files:
            if path in files:
                continue
            if len(files) >= MAX_CLOSURE_FILES:
                return IncludeClosure(tuple(files), f"the CI files include more than {MAX_CLOSURE_FILES} files")
            files.append(path)
            if (children := trigger_includes(read(path) or "")) is None:
                return IncludeClosure(tuple(files), f"a child pipeline of {path} has a form the rules cannot read")
            pending.extend(children)
    return IncludeClosure(tuple(sorted({*files, *ruled_ci_files().get(project, frozenset())})), "")


def file_at(run: GitRun, commit: str) -> FileReader:
    def read(path: str) -> str | None:
        code, text = run("show", f"{commit}:{path}")
        return text if code == 0 else None

    return read


def definition_digest(run: GitRun, repository: RemoteRepository, sha: str) -> str:
    """What an approval covers: the CI files *sha* holds, by content alone; ``""`` when they cannot all be listed."""
    files = definition_files(file_at(run, sha), repository.project, forge=repository.forge)
    if files.refusal:
        return ""
    code, held = run("ls-tree", "-r", sha, "--", *files.files)
    return hashlib.sha256("\0".join([*files.files, held]).encode()).hexdigest() if code == 0 else ""
