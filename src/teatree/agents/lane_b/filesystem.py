"""File System capability — read/write/edit/search jailed to the worktree root.

The four tools are teatree-owned ``FunctionToolset`` functions (adopting
pydantic_ai's native toolset primitive rather than hand-rolling a toolset
framework). Every path argument is resolved through :func:`resolve_within` before
any I/O, so a ``../`` traversal or an absolute path outside the jail root is
refused with a :class:`PathTraversalError` — the capability can only ever touch
files under the dispatch's own worktree. The one widening is ``Read``: a path the jail
refuses or cannot find falls back to an exact registered skill file
(:class:`~teatree.agents.skill_files.SkillFileIndex`), so a skill's cited reference
is readable from any worktree — and, via :func:`build_skill_file_toolset`, from none.

A path is then opened through :class:`~teatree.agents.lane_b.confined_files.ConfinedRoots`, which hands it to the
root that holds it and opens it one component at a time through no link, so a path that is a link when it is opened
is refused; a path under no root is refused.

That refusal, and every other way these tools can fail on the model's own input,
is a :class:`~teatree.agents.lane_b.tool_errors.ToolInputError`, so
:class:`~teatree.agents.lane_b.gating.HardDenyToolset` hands the model the reason
as a bounded retryable tool error instead of the run dying on it.
"""

import contextlib
from pathlib import Path
from typing import BinaryIO, Final

from pydantic_ai.toolsets.function import FunctionToolset

from teatree.agents.lane_b.confined_files import ConfinedRoots
from teatree.agents.lane_b.tool_errors import ToolInputError
from teatree.agents.lane_b.tool_names import TOOL_EDIT, TOOL_GREP, TOOL_READ, TOOL_WRITE
from teatree.agents.skill_files import NO_SKILL_FILES, SkillFileIndex

_MAX_READ_BYTES = 1_000_000
_MAX_SEARCH_HITS = 200
READ_DEFAULT_LIMIT_LINES: Final = 2000


class PathTraversalError(ToolInputError, ValueError):
    """A tool path resolved outside its jail root — refused before any I/O."""


class NotASkillFileError(ToolInputError, ValueError):
    """A worktree-less ``Read`` named something other than a registered skill file."""


class SubstringNotFoundError(ToolInputError, ValueError):
    """``edit_file``'s *old* text is not in the file — nothing was written."""


class InvalidReadWindowError(ToolInputError, ValueError):
    """``read_file`` was handed a negative ``offset`` or ``limit``."""


def resolve_within(root: Path, candidate: str) -> Path:
    """Resolve *candidate* under *root*, refusing any escape from the jail.

    A relative path is joined onto *root*; an absolute path is accepted only when
    it is already inside *root*. The fully-resolved (symlink- and ``..``-collapsed)
    path must remain within the fully-resolved *root*, so neither ``../`` nor a
    symlink pointing outside can escape. Raises :class:`PathTraversalError`
    otherwise — the single normalization boundary every File System tool passes.
    """
    root_resolved = root.resolve()
    raw = Path(candidate)
    joined = raw if raw.is_absolute() else root_resolved / raw
    resolved = joined.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        msg = f"path {candidate!r} resolves outside the worktree root {str(root_resolved)!r}"
        raise PathTraversalError(msg)
    return resolved


def resolve_readable(root: Path, read_roots: tuple[Path, ...], candidate: str) -> Path:
    """Resolve a read under *root*, or an absolute *candidate* under one of the read-only *read_roots*."""
    if Path(candidate).is_absolute():
        for read_root in read_roots:
            with contextlib.suppress(PathTraversalError):
                return resolve_within(read_root, candidate)
    return resolve_within(root, candidate)


def build_filesystem_toolset(
    root: Path,
    *,
    allow_write: bool = True,
    read_roots: tuple[Path, ...] = (),
    skill_files: SkillFileIndex = NO_SKILL_FILES,
) -> FunctionToolset[None]:
    """Assemble the File System ``FunctionToolset`` jailed to *root*.

    *allow_write* is ``False`` for a read-only phase so the write/edit tools are
    never even registered (belt-and-braces with the phase-scoped filter): a
    read-only dispatch's toolset carries no mutation surface at all.
    """
    toolset: FunctionToolset[None] = FunctionToolset()
    confined = ConfinedRoots(root, read_roots, skill_files)

    def read_file(path: str, offset: int = 0, limit: int = READ_DEFAULT_LIMIT_LINES) -> str:
        """Read a UTF-8 text file under the worktree (or a registered skill file), returning its content.

        Args:
            path: The file to read, relative to the worktree.
            offset: How many lines to skip before the first line returned.
            limit: The most lines returned; a longer file ends with a trailer naming the offset to continue from.
        """
        try:
            target = resolve_readable(root, read_roots, path)
        except PathTraversalError:
            if (registered := skill_files.lookup(path)) is None:
                raise
            target = registered
        else:
            if not target.is_file() and (registered := skill_files.lookup(path)) is not None:
                target = registered
        with confined.reader(target) as handle:
            return _read_window(handle, offset=offset, limit=limit)

    def search_files(pattern: str, glob: str = "**/*") -> list[str]:
        """Return worktree file paths whose text contains *pattern* (substring)."""
        return _search(confined, root, pattern, glob)

    # Exposed under the skill/SDK vocabulary (Read/Grep/Write/Edit) so a skill
    # instruction naming ``Read`` maps to the actual tool; the pythonic function
    # names stay descriptive. See :mod:`teatree.agents.lane_b.tool_names`.
    toolset.add_function(read_file, takes_ctx=False, name=TOOL_READ)
    toolset.add_function(search_files, takes_ctx=False, name=TOOL_GREP)
    if allow_write:
        _add_write_tools(toolset, root, confined)
    return toolset


def _read_window(handle: BinaryIO, *, offset: int, limit: int) -> str:
    """Stream lines ``offset`` to ``offset + limit`` of *handle*, never holding more than :data:`_MAX_READ_BYTES`."""
    if offset < 0 or limit < 0:
        msg = f"offset and limit must be >= 0, got offset={offset} limit={limit}"
        raise InvalidReadWindowError(msg)
    skipped = 0
    while skipped < offset:
        chunk = handle.readline(_MAX_READ_BYTES)
        if not chunk:
            return ""
        skipped += chunk.endswith(b"\n")
    window = bytearray()
    lines = 0
    while lines < limit and len(window) < _MAX_READ_BYTES:
        chunk = handle.readline(_MAX_READ_BYTES - len(window))
        if not chunk:
            break
        window += chunk
        lines += chunk.endswith(b"\n")
    more = limit > 0 and lines == limit and handle.read(1) != b""
    text = window.decode("utf-8", errors="replace")
    if more:
        text += f"[... truncated at {limit} lines; call Read with offset={offset + limit} for the rest ...]"
    return text


def build_skill_file_toolset(skill_files: SkillFileIndex) -> FunctionToolset[None]:
    """A ``Read``-only toolset over exactly the registered skill files, for a dispatch with no worktree."""
    toolset: FunctionToolset[None] = FunctionToolset()
    confined = ConfinedRoots(None, (), skill_files)

    def read_file(path: str, offset: int = 0, limit: int = READ_DEFAULT_LIMIT_LINES) -> str:
        """Read a registered skill file (``skills/<skill>/SKILL.md`` or ``skills/<skill>/references/<f>.md``).

        Args:
            path: The skill file to read.
            offset: How many lines to skip before the first line returned.
            limit: The most lines returned; a longer file ends with a trailer naming the offset to continue from.
        """
        if (registered := skill_files.lookup(path)) is None:
            msg = f"{path!r} is not a skill file; this dispatch has no worktree, so Read reaches skill files only"
            raise NotASkillFileError(msg)
        with confined.reader(registered) as handle:
            return _read_window(handle, offset=offset, limit=limit)

    toolset.add_function(read_file, takes_ctx=False, name=TOOL_READ)
    return toolset


def _jailed_pattern(glob: str) -> str:
    """The ``rglob`` pattern for *glob*, refusing one that walks out of the jail.

    ``rglob`` honours ``..`` segments, so an unchecked pattern enumerates the whole
    filesystem without ever passing :func:`resolve_within`.
    """
    pattern = Path(glob.removeprefix("**/") or "*")
    if pattern.is_absolute() or ".." in pattern.parts:
        msg = f"glob {glob!r} resolves outside the worktree root"
        raise PathTraversalError(msg)
    return str(pattern)


def _contained_file(root_resolved: Path, candidate: Path) -> Path | None:
    """The real location of *candidate* when it is a regular file inside the jail, else ``None``."""
    try:
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
    except OSError:
        return None
    return resolved if root_resolved in resolved.parents else None


def _search(confined: ConfinedRoots, root: Path, pattern: str, glob: str) -> list[str]:
    """Substring-search worktree files, capped at :data:`_MAX_SEARCH_HITS`."""
    root_resolved = root.resolve()
    hits: list[str] = []
    for candidate in sorted(root_resolved.rglob(_jailed_pattern(glob))):
        if (real := _contained_file(root_resolved, candidate)) is None:
            continue
        try:
            with confined.reader(real) as handle:
                text = handle.read(_MAX_READ_BYTES).decode("utf-8", errors="ignore")
        except (OSError, ToolInputError):
            continue
        if pattern in text:
            hits.append(str(candidate.relative_to(root_resolved)))
        if len(hits) >= _MAX_SEARCH_HITS:
            break
    return hits


def _add_write_tools(toolset: FunctionToolset[None], root: Path, confined: ConfinedRoots) -> None:
    """Register the mutating File System tools (write/edit) jailed to *root*."""

    def write_file(path: str, content: str) -> str:
        """Create or overwrite a UTF-8 text file under the worktree."""
        confined.write_text(resolve_within(root, path), content)
        return f"wrote {len(content)} chars to {path}"

    def edit_file(path: str, old: str, new: str) -> str:
        """Replace the first occurrence of *old* with *new* in a worktree file."""
        target = resolve_within(root, path)
        text = confined.read_text(target)
        if old not in text:
            msg = f"substring not found in {path!r}; no edit made"
            raise SubstringNotFoundError(msg)
        confined.write_text(target, text.replace(old, new, 1))
        return f"edited {path}"

    toolset.add_function(write_file, takes_ctx=False, name=TOOL_WRITE)
    toolset.add_function(edit_file, takes_ctx=False, name=TOOL_EDIT)
