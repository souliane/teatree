"""Select disk-reading tests alongside the import graph for changes to code and assets.

A reader can name a file directly or enumerate a containing directory. The local
and merge-request selectors share this textual lookup and scan each test file once.
"""

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from teatree.quality.disk_reader_imports import consumer_paths
from teatree.quality.test_path_mirror import collect_test_files

DOC_SUFFIXES: tuple[str, ...] = (".md", ".markdown")
DOC_TREE_PREFIXES: tuple[str, ...] = ("docs/",)

#: Roots whose non-python files are runtime fixture data a test may parse — the
#: shared classifier already forces FULL for them, and that stays.
_CODE_ROOTS: tuple[str, ...] = ("src/", "tests/")
_PYTHON_SUFFIXES: tuple[str, ...] = (".py", ".pyi")


def is_doc_path(path: str) -> bool:
    """True when *path* is documentation with no executable semantics."""
    if path.startswith(_CODE_ROOTS) or path.endswith(_PYTHON_SUFFIXES):
        return False
    return path.startswith(DOC_TREE_PREFIXES) or path.endswith(DOC_SUFFIXES)


def reference_tokens(paths: Iterable[str | Path]) -> frozenset[str]:
    """Every literal a test could use to reach one of *paths*.

    The full posix path, the basename, and each containing directory prefix — a
    test that resolves ``REPO_ROOT / "docs" / "generated" / x`` names none of the
    joined forms but does name ``"docs"``, so directory prefixes keep the map
    over-selecting rather than under-selecting.
    """
    tokens: set[str] = set()
    for changed in paths:
        path = str(changed)
        parts = path.split("/")
        tokens.add(path)
        tokens.add(parts[-1])
        if parts[-1].endswith(_PYTHON_SUFFIXES) and not path.startswith(_CODE_ROOTS):
            tokens.add(Path(parts[-1]).stem)
        tokens.update("/".join(parts[:index]) + "/" for index in range(1, len(parts)))
    return frozenset(tokens)


def disk_reference_reader_lookup(root: Path) -> Callable[[frozenset[str]], tuple[str, ...]]:
    """Find explicit filenames, directory literals and paths assembled with pathlib's slash operator."""

    def lookup(tokens: frozenset[str]) -> tuple[str, ...]:
        if not tokens:
            return ()
        literals = {token for token in tokens if not (token.endswith("/") and token.startswith(_CODE_ROOTS))}
        directories = {
            "/".join(parts[index:])
            for token in tokens
            if token.endswith("/")
            for parts in [token.rstrip("/").split("/")]
            for index in range(len(parts))
        }
        names = "|".join(map(re.escape, sorted(directories)))
        directory = re.compile(rf"""(?:/\s*|(?:Path|joinpath|glob)\(\s*)['"](?:\./)?(?:{names})/?['"]""")
        compound = {quote + name + quote for name in directories if "/" in name for quote in ("'", '"')}
        files = [Path(token) for token in literals if "/" in token and not token.endswith("/")]
        glob = re.compile(r"""\br?glob\(\s*['"]([^'"\n]+/[^'"\n]+)['"]""")

        def matches(source: str) -> bool:
            if any(token in source for token in literals):
                return True
            normalized = re.sub(r"""['"]\s*/\s*['"]""", "/", source)
            return (
                bool(directories and directory.search(normalized))
                or any(part in normalized for part in compound)
                or any(path.full_match("**/" + pattern) for pattern in glob.findall(normalized) for path in files)
            )

        readers: set[Path] = set()
        sources: dict[Path, str] = {}
        for path in collect_test_files(root, strict=True):
            source = path.read_text(encoding="utf-8")
            relative = path.relative_to(root)
            sources[relative] = source
            if matches(source):
                readers.add(relative)
        return consumer_paths(sources, readers, matches)

    return lookup
