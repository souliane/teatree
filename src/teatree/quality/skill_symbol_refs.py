"""Resolve teatree-shaped symbol references in ``skills/**/*.md`` against the tree.

A worked example in a skill that names a plausible-but-absent teatree module,
path, or symbol reads to a skimming agent as a work item rather than an
illustration — agents have opened branches implementing the illustration. The
symbol has no Python import to break and no test to turn red, so nothing catches
it. This walk does: every teatree-shaped reference a skill makes must resolve
against the live tree.

Seven reference shapes are extracted:

- a repo path under ``src/teatree/`` — must exist on disk.
- a repo path under any other top-level directory of the tree — checked only
    when it names a file under a directory that exists, because outside
    ``src/teatree/`` those top-level names recur in prose (``dev/staging``) and
    in stand-in namespaces (``src/acme/billing/sweep.py``).
- a backtick-quoted package-relative path in charter mode — expanded through
    an indexed ``src/teatree/`` package root when that root is unique.
- a dotted ``teatree.<...>`` name — the longest importable module prefix is
    imported and the remaining segments are walked with ``getattr``.
- a bare module-local ``<module>.<SYMBOL>`` name (``phase_tools.PHASE_TOOLS``,
    ``hook_router._HANDLERS``) — resolved against every indexed module of
    that basename. Anchoring only on the literal ``teatree`` missed this shape
    entirely, and a resolving path citation beside it made it read as vouched
    for. Widening is bounded at both ends so third-party and attribute-access
    tokens stay out: the head must name a module the tree actually ships, and
    the tail must be module-symbol-shaped (``UPPER_SNAKE`` or ``_private``), so
    ``typer.Exit``, ``permissions.allow`` and ``overlay.config`` are not ours.
- a path-qualified ``<dir>/<module>.<SYMBOL>`` name
    (``hooks/scripts/main_clone_guard.handle_block_main_clone_mutation``) — the
    module-local reading with the directory kept as the qualifier. The
    reference admits two readings and only the path one was tried, so a live
    symbol read as an absent path; the path reading still goes first, so a
    genuine path miss is caught, and the qualifier discriminates rather than
    being stripped, so a same-basename module in another directory cannot vouch
    for the reference.
- a ``from teatree.<mod> import a, b`` statement — the module plus each
    imported name.

Exempt (never flagged):

- a line carrying ``skill-symbol-ref: <reason>``. When the next non-blank line
    opens a fenced code block the exemption covers that whole block. The reason
    is required, and documents why the reference resolves to nothing — a
    deliberately fictional illustration, an entry-point group, a config-section
    header.
- a dotted name inside a bracketed header (``[teatree.mr_reminder]``,
    ``[project.entry-points."teatree.overlays"]``) — a config section or
    entry-point group, not an importable name.
- a dotted name whose last segment is a file extension (``teatree.pth``).
- a path carrying an elision — a glob (``src/teatree/loop/scanners/*``) or an
    ellipsis (``src/...py``).

A dotted name resolves only through source. Python reads any bare directory as an
implicit namespace package, so a retired module's leftover directory — even one
holding nothing but ``__pycache__`` — would otherwise vouch for the citation that
outlived it, silently and differently in every clone.

The remedy for a fictional illustration is a placeholder namespace the walk does
not recognise as teatree-shaped (``src/acme/...``), not a pragma: a name outside
the tree cannot be misread as a work item in the first place.
"""

import importlib
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

PRAGMA = re.compile(r"skill-symbol-ref:\s*\S")
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_PATH = re.compile(r"src/teatree/[A-Za-z0-9_.][A-Za-z0-9_./*-]*")
_DOTTED = re.compile(r"\bteatree(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
_FROM_IMPORT = re.compile(r"\bfrom\s+(teatree(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s+import\s+(.+)")
_BRACKETED = re.compile(r"\[[A-Za-z0-9_.\"'-]+\](?!\()")
_BARE = re.compile(r"(?<![\w./-])[a-z_][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
_MODULE_SYMBOL = re.compile(r"[A-Z][A-Z0-9_]*|_[A-Za-z0-9_]+")
_NON_MODULE_TAILS = frozenset({"cfg", "json", "lock", "md", "pth", "py", "sqlite3", "toml", "txt", "yaml", "yml"})
_ELISIONS = ("*", "...")
_TEATREE_SRC = "src/teatree/"
INDEXED_PACKAGES = ("src/teatree", "hooks")
#: A slash-bearing reference whose tail names a file, so only the path reading applies.
_NO_SYMBOL_READING = "the tail names no module symbol"


@dataclass(frozen=True)
class SymbolRefFinding:
    """One teatree-shaped reference found in a skill file.

    ``reason`` is ``None`` when the reference resolves against the live tree,
    and a human-readable failure string when it does not.
    """

    path: Path
    lineno: int
    ref: str
    reason: str | None


@dataclass(frozen=True)
class RepoIndex:
    """What the live tree offers a skill's bare references to resolve against."""

    repo_root: Path
    modules: dict[str, tuple[str, ...]]
    path_pattern: re.Pattern[str]
    package_roots: dict[str, tuple[str, ...]]
    package_path_pattern: re.Pattern[str]

    def is_citation(self, ref: str) -> bool:
        """Whether a path reference names a repo file rather than prose or a stand-in.

        Outside ``src/teatree/`` the tree's own top-level names recur in prose
        (``dev/staging``, ``docs/skills``) and in stand-in namespaces
        (``src/acme/billing/sweep.py``), so a citation has to look like a file
        the tree could hold — a suffix, under a directory that exists.
        """
        if ref.startswith(_TEATREE_SRC):
            return True
        candidate = self.repo_root / ref
        return bool(candidate.suffix) and candidate.parent.is_dir()


@lru_cache(maxsize=8)
def build_repo_index(repo_root: Path) -> RepoIndex:
    """Index the importable modules and top-level directories a skill can name."""
    _ensure_repo_root_importable(repo_root)
    modules: dict[str, list[str]] = {}
    for package in INDEXED_PACKAGES:
        for source in sorted((repo_root / package).rglob("*.py")):
            parts = source.relative_to(repo_root).with_suffix("").parts
            parts = parts[1:] if parts[0] == "src" else parts
            parts = parts[:-1] if parts[-1] == "__init__" else parts
            modules.setdefault(parts[-1], []).append(".".join(parts))
    tops = sorted(re.escape(entry.name) for entry in repo_root.iterdir() if entry.is_dir() and entry.name[0] != ".")
    package_roots: dict[str, list[str]] = {}
    for directory in (repo_root / "src" / "teatree").rglob("*"):
        if directory.is_dir() and (directory / "__init__.py").is_file():
            package_roots.setdefault(directory.name, []).append(str(directory.relative_to(repo_root)))
    package_names = "|".join(re.escape(name) for name in sorted(package_roots, key=len, reverse=True))
    return RepoIndex(
        repo_root=repo_root,
        modules={basename: tuple(dotted) for basename, dotted in modules.items()},
        path_pattern=re.compile(rf"(?<![\w/.-])(?:{'|'.join(tops)})/[A-Za-z0-9_.][A-Za-z0-9_./*-]*"),
        package_roots={name: tuple(paths) for name, paths in package_roots.items()},
        package_path_pattern=re.compile(rf"`((?:{package_names})/[A-Za-z0-9_./*-]+)`"),
    )


def _ensure_repo_root_importable(repo_root: Path) -> None:
    """Append *repo_root* to ``sys.path`` so a top-level package outside ``src/`` (``hooks``) imports.

    The editable install only exposes ``src/teatree`` on ``sys.path`` — a console-script entry
    point's own ``sys.path`` never carries the repo root, unlike a pytest run (whose rootdir
    insertion does), so every ``hooks/``-rooted citation reported a false "unresolved" outside
    a test run. Appended, never inserted, so it is a fallback and never shadows a real package.
    """
    root_str = str(repo_root)
    if root_str not in sys.path:
        sys.path.append(root_str)


def resolve_repo_path(ref: str, repo_root: Path, *, charter: bool = False) -> str | None:
    """Accept existing paths and, in charter mode, suffixless ``.py`` and app ``templates``/``static`` paths."""
    path = repo_root / ref
    if path.exists():
        return None
    if charter and not path.suffix and path.with_suffix(".py").is_file():
        return None
    if charter and ref.startswith(_TEATREE_SRC):
        relative = ref.removeprefix(_TEATREE_SRC)
        app = relative.split("/", 1)[0]
        if any((repo_root / _TEATREE_SRC / app / root / relative).exists() for root in ("templates", "static")):
            return None
    return "no such path in the tree"


def resolve_module_local(ref: str, index: RepoIndex) -> str | None:
    """Resolve ``<module>.<SYMBOL>`` against every indexed module of that basename.

    A basename the tree ships more than once resolves when any one of them
    carries the symbol — the reference is unqualified, so any reading that holds
    is a reading the skill's reader can take.
    """
    head, _, tail = ref.partition(".")
    reasons: list[str] = []
    for dotted in index.modules.get(head, ()):
        reason = resolve_dotted(f"{dotted}.{tail}")
        if reason is None:
            return None
        reasons.append(reason)
    return "; ".join(dict.fromkeys(reasons)) or f"no module named {head!r} in the tree"


def resolve_path_qualified_symbol(ref: str, index: RepoIndex) -> str | None:
    """Resolve ``<dir>/<module>.<SYMBOL>`` as the module symbol its tail names.

    The directory is carried into the candidate's dotted name rather than
    discarded, so only a module living under it can answer:
    ``hooks/scripts/main_clone_guard.handle_block_main_clone_mutation`` resolves
    against the hook leaf alone, never against the same-basename
    ``core/gates/`` module beside it.
    """
    directory, _, tail = ref.rpartition("/")
    head, _, symbol = tail.partition(".")
    if not symbol or symbol.partition(".")[0] in _NON_MODULE_TAILS:
        return _NO_SYMBOL_READING
    qualified = f"{_dotted_prefix(directory)}.{head}"
    reasons: list[str] = []
    for dotted in index.modules.get(head, ()):
        if dotted != qualified and not dotted.endswith(f".{qualified}"):
            continue
        reason = resolve_dotted(f"{dotted}.{symbol}")
        if reason is None:
            return None
        reasons.append(reason)
    return "; ".join(dict.fromkeys(reasons)) or f"no module named {qualified!r} in the tree"


def _dotted_prefix(directory: str) -> str:
    """A repo directory as the dotted prefix the module index keys it under."""
    parts = directory.split("/")
    return ".".join(parts[1:] if parts[0] == "src" else parts)


def resolve_dotted(dotted: str) -> str | None:
    """Resolve a dotted teatree name; return ``None`` if it resolves, else why not.

    The longest importable prefix wins, so a class or function tail
    (``teatree.core.notify.notify_user``) resolves through its module the same
    way an import would.
    """
    parts = dotted.split(".")
    for depth in range(len(parts), 0, -1):
        prefix = ".".join(parts[:depth])
        try:
            module = importlib.import_module(prefix)
        except ModuleNotFoundError as exc:
            missing = exc.name or ""
            if prefix != missing and not prefix.startswith(f"{missing}."):
                # PREFIX itself was found; the failure is a package missing further down ITS OWN
                # import chain (e.g. a pytest-plugin module needing ``pytest``, absent from the
                # lean globally-installed `t3` tool's venv) — that says nothing about whether the
                # citation is stale, so it is not reported as one.
                return None
            continue
        except ImportError:
            continue
        except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
            return f"{type(exc).__name__}: {exc}"
        if getattr(module, "__file__", None) is None:
            return f"{prefix} is a directory the tree carries, not a module it ships"
        return _walk_attributes(module, parts, depth)
    return f"no importable module in {dotted!r}"


def _walk_attributes(module: object, parts: list[str], depth: int) -> str | None:
    obj = module
    for index in range(depth, len(parts)):
        name = parts[index]
        if name in getattr(obj, "__annotations__", {}):
            return None
        if not hasattr(obj, name):
            return f"{'.'.join(parts[:index])} has no attribute {name!r}"
        obj = getattr(obj, name)
    return None


def _exempt_lines(source: str) -> set[int]:
    """Line numbers the pragma exempts — its own line, or the fenced block it introduces."""
    exempt: set[int] = set()
    pragma_seen = False
    inside_exempt_fence = False
    for lineno, line in enumerate(source.splitlines(), start=1):
        if _FENCE.match(line):
            if inside_exempt_fence or pragma_seen:
                exempt.add(lineno)
            inside_exempt_fence = pragma_seen and not inside_exempt_fence
            pragma_seen = False
            continue
        if inside_exempt_fence:
            exempt.add(lineno)
            continue
        if PRAGMA.search(line):
            pragma_seen = True
            exempt.add(lineno)
        elif line.strip():
            pragma_seen = False
    return exempt


def _bracketed_spans(line: str) -> list[tuple[int, int]]:
    return [match.span() for match in _BRACKETED.finditer(line)]


def _is_bracketed(span: tuple[int, int], spans: Iterable[tuple[int, int]]) -> bool:
    return any(start <= span[0] and span[1] <= end for start, end in spans)


def _imported_names(clause: str) -> list[str]:
    names = []
    for chunk in clause.strip().strip("()").split(","):
        token = chunk.strip().strip("()`\"'").split(" as ")[0].strip()
        if token.isidentifier():
            names.append(token)
    return names


def _names_no_module(tail: str) -> bool:
    """Whether *tail* can be no path below a package: ``github/oauth-app`` is an entry of the secret store."""
    last = tail.rstrip("/").rpartition("/")[2]
    return "." not in last and not last.isidentifier()


def _path_refs(line: str, index: RepoIndex, *, charter: bool = False) -> Iterator[str]:
    claimed: list[tuple[int, int]] = []
    for match in index.package_path_pattern.finditer(line) if charter else ():
        root, _, tail = match.group(1).partition("/")
        if any(elision in tail for elision in _ELISIONS) or _names_no_module(tail):
            continue
        paths = index.package_roots[root]
        repo_candidate = index.repo_root / match.group(1)
        if repo_candidate.exists() or repo_candidate.with_suffix(".py").is_file():
            continue
        viable = [
            path
            for path in paths
            if (index.repo_root / path / tail).exists()
            or (not tail.endswith("/") and (index.repo_root / path / tail).with_suffix(".py").is_file())
        ]
        selected = viable or paths
        yield f"{selected[0]}/{tail}" if len(selected) == 1 else match.group(1)
        claimed.append(match.span())
    for pattern in (_PATH, index.path_pattern):
        for match in pattern.finditer(line):
            if any(start <= match.start() and match.end() <= end for start, end in claimed):
                continue
            ref = match.group().rstrip("`.,;:)")
            if not any(elision in ref for elision in _ELISIONS) and index.is_citation(ref):
                yield ref


def _refs_in_line(line: str, index: RepoIndex, *, charter: bool = False) -> list[str]:
    refs: list[str] = list(_path_refs(line, index, charter=charter))
    spans = _bracketed_spans(line)
    for match in _DOTTED.finditer(line):
        dotted = match.group()
        if _is_bracketed(match.span(), spans) or dotted.rsplit(".", 1)[-1] in _NON_MODULE_TAILS:
            continue
        refs.append(dotted)
    for match in _BARE.finditer(line):
        bare = match.group()
        head, _, tail = bare.partition(".")
        if _is_bracketed(match.span(), spans) or head not in index.modules:
            continue
        if _MODULE_SYMBOL.fullmatch(tail.partition(".")[0]):
            refs.append(bare)
    for match in _FROM_IMPORT.finditer(line):
        module, clause = match.group(1), match.group(2)
        refs.extend(f"{module}.{name}" for name in _imported_names(clause))
    return refs


def _resolve(ref: str, index: RepoIndex, beside: Path, *, charter: bool = False) -> str | None:
    """Try every reading the reference admits, a file *beside* the document too; unresolved only when all fail."""
    if "/" not in ref:
        return resolve_dotted(ref) if ref.partition(".")[0] == "teatree" else resolve_module_local(ref, index)
    path_reason = resolve_repo_path(ref, index.repo_root, charter=charter)
    if path_reason is None or (beside / ref).is_file():
        return None
    symbol_reason = resolve_path_qualified_symbol(ref, index)
    if symbol_reason is None:
        return None
    return path_reason if symbol_reason == _NO_SYMBOL_READING else f"{path_reason}; {symbol_reason}"


def scan_source(source: str, path: Path, repo_root: Path, *, charter: bool = False) -> list[SymbolRefFinding]:
    """Extract and resolve every teatree-shaped reference in a skill document."""
    index = build_repo_index(repo_root)
    exempt = _exempt_lines(source)
    findings: list[SymbolRefFinding] = []
    seen: set[tuple[int, str]] = set()
    for lineno, line in enumerate(source.splitlines(), start=1):
        if lineno in exempt:
            continue
        for ref in _refs_in_line(line, index, charter=charter):
            if (lineno, ref) in seen:
                continue
            seen.add((lineno, ref))
            reason = _resolve(ref, index, path.parent, charter=charter)
            findings.append(SymbolRefFinding(path=path, lineno=lineno, ref=ref, reason=reason))
    return findings


def scan_file(path: Path, repo_root: Path, *, charter: bool = False) -> list[SymbolRefFinding]:
    return scan_source(path.read_text(encoding="utf-8"), path, repo_root, charter=charter)


def scan_tree(skills_root: Path, repo_root: Path) -> list[SymbolRefFinding]:
    findings: list[SymbolRefFinding] = []
    for path in sorted(skills_root.rglob("*.md")):
        findings.extend(scan_file(path, repo_root))
    return findings
