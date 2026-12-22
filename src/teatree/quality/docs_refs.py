import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from teatree.quality.docs_map import Finding
from teatree.quality.docs_markdown import headings, render_document
from teatree.quality.skill_symbol_refs import PRAGMA

_PATH = re.compile(
    r"(?P<path>(?:[\w.-]+/)*[\w.-]+\.(?:py|md|toml|yaml|yml|sh|json))(?![A-Za-z0-9_])(?:::(?P<symbol>\w+(?:\.\w+)*))?"
)
_LINES = re.compile(r"\.(?:py|md|toml|yaml|yml|sh):\d+")
_DOTTED = re.compile(r"\bteatree(?:\.[A-Za-z_]\w*)+(?![\w.*-])")
_BRACKETED = re.compile(r"\[[A-Za-z0-9_.\"'-]+\](?!\()")
_OWN_PAGE = re.compile(r"https://github\.com/souliane/teatree/blob/main/(?P<path>[^#?]+)")
_FILE_TAILS = {"cfg", "env", "json", "lock", "md", "pth", "py", "sqlite3", "toml", "txt", "yaml", "yml"}


def _declarations(nodes: list[ast.stmt]) -> list[ast.stmt]:
    return [
        child
        for node in nodes
        for child in (
            [node, *_declarations(node.body), *_declarations(node.orelse)] if isinstance(node, ast.If) else [node]
        )
    ]


def _entry_point_groups(source: str) -> set[str]:
    if re.search(r"entry_points\s*\(", source) is None:
        return set()
    tree = ast.parse(source)
    constants = {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
    }
    names = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or ast.unparse(call.func).rsplit(".", 1)[-1] != "entry_points":
            continue
        for keyword in call.keywords:
            value = keyword.value
            group = constants.get(value.id) if isinstance(value, ast.Name) else getattr(value, "value", None)
            if keyword.arg == "group" and isinstance(group, str):
                names.add(group)
    return names


@dataclass
class ReferenceIndex:
    root: Path
    parsed: dict[str, ast.Module] = field(default_factory=dict)
    packages: dict[str, list[Path]] = field(default_factory=dict)
    metadata: frozenset[str] | None = None
    tracked: frozenset[str] | None = None

    def is_source(self, path: Path) -> bool:
        try:
            relative = path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return False
        return path.is_file() and (self.tracked is None or relative in self.tracked)

    def is_metadata(self, name: str) -> bool:
        if self.metadata is not None:
            return name in self.metadata
        names = set()
        for source in (self.root / "src/teatree").rglob("*.py"):
            if not self.is_source(source):
                continue
            try:
                names.update(_entry_point_groups(source.read_text(encoding="utf-8")))
            except SyntaxError:
                continue
        self.metadata = frozenset(names)
        return name in self.metadata

    def source_path(self, cited: str) -> Path | None:
        direct = self.root / cited
        if direct.is_file() or cited.startswith("src/teatree/"):
            return direct
        source = self.root / "src/teatree" / cited
        if self.is_source(source):
            return source
        if not self.packages:
            for init in (self.root / "src/teatree").rglob("__init__.py"):
                if self.is_source(init):
                    self.packages.setdefault(init.parent.name, []).append(init.parent)
        head, _, tail = cited.partition("/")
        candidates = [path / tail for path in self.packages.get(head, [])]
        existing = [path for path in candidates if self.is_source(path)]
        if len(existing) == 1:
            return existing[0]
        if len(candidates) == 1:
            return candidates[0]
        return direct if (self.root / head).is_dir() and not head.startswith(".") else None

    def symbol_exists(self, path: str, symbol: str) -> bool:
        if path.endswith((".yaml", ".yml")):
            return (
                re.search(
                    r"(?m)^\s*(?:-\s+)?(?:name|id):\s*[\"']?" + re.escape(symbol) + r"[\"']?\s*$",
                    (self.root / path).read_text(encoding="utf-8"),
                )
                is not None
            )
        if not path.endswith(".py"):
            return False
        if symbol in {"__file__", "__name__", "__package__"}:
            return True
        if path not in self.parsed:
            try:
                self.parsed[path] = ast.parse((self.root / path).read_text(encoding="utf-8"))
            except SyntaxError:
                return False
        nodes: list[ast.stmt] = _declarations(self.parsed[path].body)
        for segment in symbol.split("."):
            found = next((node for node in nodes if getattr(node, "name", None) == segment), None)
            if found is not None:
                nodes = _declarations(getattr(found, "body", []))
                continue
            names = {
                target.id
                for node in nodes
                if isinstance(node, ast.Assign)
                for target in node.targets
                if isinstance(target, ast.Name)
            }
            names.update(
                node.target.id
                for node in nodes
                if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
            )
            names.update(
                alias.asname or alias.name
                for node in nodes
                if isinstance(node, (ast.Import, ast.ImportFrom))
                for alias in node.names
            )
            return segment in names and segment == symbol.rsplit(".", maxsplit=1)[-1]
        return True

    def dotted_exists(self, name: str) -> bool:
        parts = name.split(".")
        for size in range(len(parts), 0, -1):
            path = Path("src", *parts[:size])
            for candidate in (path.with_suffix(".py"), path / "__init__.py"):
                if self.is_source(self.root / candidate):
                    return size == len(parts) or self.symbol_exists(candidate.as_posix(), ".".join(parts[size:]))
        return False


def _path_findings(path: str, span: str, index: ReferenceIndex) -> list[Finding]:
    route = re.match(r"^(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (/\S+)", span)
    findings = []
    for match in _PATH.finditer(span):
        cited, symbol = match["path"], match["symbol"]
        if route and route.start(1) <= match.start() < route.end(1):
            continue
        token = span[: match.end()].rsplit(maxsplit=1)[-1]
        if any(mark in token for mark in ("<", "...", "*", "$", "~")):
            continue
        target = index.source_path(cited)
        relative = (index.root / path).parent / cited
        if (target is None or not index.is_source(target)) and index.is_source(relative):
            target = relative
        if target is None:
            continue
        if not index.is_source(target):
            findings.append(Finding(path, "symbols", f"missing path: {cited}"))
        elif symbol and not index.symbol_exists(target.relative_to(index.root).as_posix(), symbol):
            findings.append(Finding(path, "symbols", f"missing symbol: {cited}::{symbol}"))
    return findings


def check_references(
    path: str, text: str, index: ReferenceIndex, allowed: frozenset[str] = frozenset()
) -> list[Finding]:
    findings = []
    pending_example, exempt_fence = False, False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            exempt_fence = pending_example and not exempt_fence
            pending_example = False
            continue
        if PRAGMA.search(line.replace("-->", "")):
            pending_example = True
            continue
        if exempt_fence:
            continue
        if line.strip():
            pending_example = False
        if _LINES.search(line):
            findings.append(Finding(path, "line_numbers", "replace numeric source citation with path::Symbol"))
        for span in re.findall(r"`([^`\n]+)`", line):
            findings.extend(_path_findings(path, span, index))
            findings.extend(
                Finding(path, "symbols", f"missing symbol: {dotted}")
                for dotted in _DOTTED.findall(_BRACKETED.sub("", span))
                if dotted not in allowed
                and dotted.rsplit(".", 1)[-1] not in _FILE_TAILS
                and not index.dotted_exists(dotted)
                and not index.is_metadata(dotted)
            )
    return findings


def _anchors(target: Path, root: Path, cache: dict[Path, frozenset[str]]) -> frozenset[str]:
    resolved = target.resolve()
    if resolved not in cache:
        cache[resolved] = headings(
            target.read_text(encoding="utf-8"),
            github=not resolved.is_relative_to((root / "docs").resolve()),
        )
    return cache[resolved]


def check_links(
    path: str, text: str, root: Path, *, anchor_cache: dict[Path, frozenset[str]] | None = None
) -> list[Finding]:
    findings = []
    cache = anchor_cache if anchor_cache is not None else {}
    for raw in render_document(text, github=not path.startswith("docs/")).links:
        link = urlsplit(raw)
        if link.scheme or link.netloc or raw == "url" or raw.startswith("..."):
            continue
        target = (root / path).parent / unquote(link.path) if link.path else root / path
        if not target.resolve().is_relative_to(root.resolve()):
            findings.append(Finding(path, "links", f"link target is outside the repository: {raw}"))
        elif not target.exists():
            findings.append(Finding(path, "links", f"missing link target: {raw}"))
        elif (
            link.fragment
            and target.is_file()
            and target.suffix == ".md"
            and unquote(link.fragment) not in _anchors(target, root, cache)
        ):
            findings.append(Finding(path, "links", f"missing link anchor: {raw}"))
    return findings


def check_github_anchors(
    path: str, text: str, root: Path, *, anchor_cache: dict[Path, frozenset[str]] | None = None
) -> list[Finding]:
    """A link to a heading must land on GitHub as well: the site honours ids and slugs that GitHub does not."""
    findings = []
    cache = anchor_cache if anchor_cache is not None else {}
    for raw in render_document(text, github=not path.startswith("docs/")).links:
        link, own = urlsplit(raw), _OWN_PAGE.match(raw)
        if not link.fragment or ((link.scheme or link.netloc) and own is None):
            continue
        named = unquote(own["path"] if own else link.path)
        target = root / named if own else (root / path).parent / named if named else root / path
        if own and not target.is_file():
            findings.append(Finding(path, "links", f"missing link target: {raw}"))
        elif target.is_file() and target.suffix == ".md":
            if target not in cache:
                cache[target] = headings(target.read_text(encoding="utf-8"), github=True)
            if unquote(link.fragment) not in cache[target]:
                findings.append(Finding(path, "links", f"missing link anchor on GitHub: {raw}"))
    return findings
