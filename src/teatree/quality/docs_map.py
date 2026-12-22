import fnmatch
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from teatree.utils.git_run import git_env_without_overrides, run_with_status
from teatree.utils.work_tree import resolve

MAP_PATH = "docs/docs-map.toml"
CHECK_RULES = frozenset(
    {
        "map",
        "coverage",
        "symbols",
        "line_numbers",
        "links",
        "settings_keys",
        "commands",
        "facts",
    }
)


@dataclass(frozen=True)
class Finding:
    path: str
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.rule}: {self.message}"


@dataclass(frozen=True)
class DocPage:
    path: str
    title: str
    summary: str
    covers: tuple[str, ...]
    generated: tuple[str, ...]
    reviewed_at: str


@dataclass(frozen=True)
class DocsMap:
    pages: tuple[DocPage, ...]
    package_roots: tuple[str, ...]
    loose_module_roots: tuple[str, ...]
    top_level_dirs: tuple[str, ...]
    corpus: tuple[str, ...]
    rules: frozenset[str]


def repository_git(root: Path, *args: str) -> str:
    result = run_with_status(repo=str(root), args=list(args), env=git_env_without_overrides())
    if result.returncode:
        raise ValueError(result.stderr.strip() or "unreadable repository")
    return result.stdout


def tracked_paths(root: Path, *, use_index: bool = False) -> frozenset[str]:
    output = resolve(root).run("ls-files", "-z") if use_index else repository_git(root, "ls-files", "-z")
    return frozenset(path for path in output.split("\0") if path)


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        message = "expected a list of nonempty strings"
        raise ValueError(message)
    return tuple(value)


def safe_path(value: str) -> bool:
    return bool(value) and not PurePosixPath(value).is_absolute() and ".." not in PurePosixPath(value).parts


def load_map(root: Path) -> DocsMap:
    data = tomllib.loads((root / MAP_PATH).read_text(encoding="utf-8"))
    pages = []
    for entry in data.get("page", []):
        path = entry.get("path", "")
        covers = _strings(entry.get("covers", []))
        stamp = entry.get("reviewed_at", "unreviewed")
        if not safe_path(path) or not path.endswith(".md") or any(not safe_path(glob) for glob in covers):
            message = f"unsafe documentation path: {path}"
            raise ValueError(message)
        if stamp not in {"introduced", "unreviewed"} and re.fullmatch(r"[0-9a-f]{40}", stamp) is None:
            message = f"invalid review base for {path}"
            raise ValueError(message)
        pages.append(
            DocPage(
                path,
                entry.get("title", ""),
                entry.get("summary", ""),
                covers,
                _strings(entry.get("generated", [])),
                stamp,
            )
        )
    if len({page.path for page in pages}) != len(pages):
        message = "duplicate documentation page path"
        raise ValueError(message)
    coverage = data.get("coverage", {})
    checks = data.get("checks", {})
    corpus = _strings(checks.get("corpus", ["docs/**/*.md"]))
    rules = frozenset(_strings(checks.get("rules", sorted(CHECK_RULES))))
    if not corpus or any(not safe_path(pattern) for pattern in corpus):
        message = "documentation corpus must contain safe repository-relative globs"
        raise ValueError(message)
    if not rules or rules - CHECK_RULES:
        message = f"missing or unknown documentation rules: {sorted(rules - CHECK_RULES)}"
        raise ValueError(message)
    return DocsMap(
        tuple(pages),
        _strings(coverage.get("package_roots", [])),
        _strings(coverage.get("loose_module_roots", [])),
        _strings(coverage.get("top_level_dirs", [])),
        corpus,
        rules,
    )


def matches(path: str, pattern: str) -> bool:
    prefix, separator, suffix = pattern.partition("**/")
    return (
        fnmatch.fnmatchcase(path, pattern)
        or (pattern.endswith("/**") and path == pattern[:-3])
        or (bool(separator) and matches(path, prefix + suffix))
    )


def check_map(mapping: DocsMap, tracked: frozenset[str]) -> list[Finding]:
    findings = [
        Finding(path, "map", "normative Markdown is outside the checked corpus")
        for path in sorted(tracked)
        if PurePosixPath(path).name in {"AGENTS.md", "CLAUDE.md", "README.md"}
        and not path.startswith("tests/fixtures/")
        and not any(matches(path, pattern) for pattern in mapping.corpus)
    ]
    globs = tuple(pattern for page in mapping.pages for pattern in page.covers)
    for page in mapping.pages:
        if page.path not in tracked:
            findings.append(Finding(page.path, "map", "mapped page is missing or untracked"))
        findings.extend(
            Finding(page.path, "map", f"glob matches no tracked source: {pattern}")
            for pattern in page.covers
            if not any(matches(path, pattern) for path in tracked)
        )
    required = set(mapping.top_level_dirs)
    for root in mapping.package_roots:
        required.update(
            f"{root}/{tail.split('/')[0]}"
            for path in tracked
            if path.startswith(f"{root}/") and "/" in (tail := path[len(root) + 1 :])
        )
    for root in mapping.loose_module_roots:
        required.update(
            path
            for path in tracked
            if path.startswith(f"{root}/") and "/" not in path[len(root) + 1 :] and path.endswith(".py")
        )
    for path in sorted(required):
        candidates = [item for item in tracked if item == path or item.startswith(f"{path}/")]
        if not candidates or not any(matches(item, glob) for item in candidates for glob in globs):
            findings.append(Finding(MAP_PATH, "coverage", f"uncovered source: {path}"))
    return findings


def corpus_paths(root: Path, mapping: DocsMap) -> tuple[Path, ...]:
    return tuple(
        sorted(
            {
                path
                for pattern in mapping.corpus
                for path in root.glob(pattern)
                if path.is_file() and path.suffix == ".md"
            }
        )
    )
