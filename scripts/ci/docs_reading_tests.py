"""The test files a change under ``docs/`` can turn red: those that read a folder of documents.

A merge request that changes only documents no test names creates no test shard. These files still run on it, in the
docs-reading jobs, so a document a folder-reading test judges is never first read on main. A file counts when it walks
a docs folder itself, or names a module that does (a helper under ``tests/``, a reader under ``src/teatree/quality/``).
The match is wide on purpose: a file run without need costs seconds, a file missed fails on main.

Run from the repo root: ``docs_reading_tests.py tests`` prints one path per line;
it exits 1 when it finds none, because an empty list would hand pytest no file and run the whole suite.
"""

import argparse
import re
import sys
from pathlib import Path

_SCANNED_ROOTS = ("src", "scripts", "tests", "hooks", "dev", "ci")
_FOLDER_WALK = re.compile(r"\b(?:r?glob|iterdir|listdir|scandir)\b|\bos\.walk\b")
_DOCS_FOLDER = re.compile(r"""["'/]docs["'/]|\bDOCS(?:_DIR|_ROOT)?\b|\bdocs_dir\b""")
_SHORTEST_MODULE_NAME = 5
#: Files the match catches that read no document: they walk the tests tree, and their CPU-time budget needs a quiet pod.
READS_NO_DOCUMENT = frozenset({"tests/test_no_full_suite_on_pre_push.py"})


def reads_a_docs_folder(text: str) -> bool:
    return bool(_DOCS_FOLDER.search(text) and _FOLDER_WALK.search(text))


def _is_test_file(path: Path) -> bool:
    return path.name.startswith("test_") or path.name.endswith("_test.py")


def docs_reading_tests(suite: str, *, root: Path = Path()) -> list[str]:
    """The test files of *suite* (a directory under *root*) that read a docs folder, as paths relative to *root*."""
    texts = {
        path: path.read_text(encoding="utf-8", errors="ignore")
        for scanned in _SCANNED_ROOTS
        if (root / scanned).is_dir()
        for path in (root / scanned).rglob("*.py")
        if "__pycache__" not in path.parts
    }
    readers = {
        path.stem
        for path, text in texts.items()
        if not _is_test_file(path) and len(path.stem) >= _SHORTEST_MODULE_NAME and reads_a_docs_folder(text)
    }
    named = re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(readers)))})\b") if readers else None
    found = (
        path.relative_to(root).as_posix()
        for path, text in texts.items()
        if path.is_relative_to(root / suite)
        and _is_test_file(path)
        and (reads_a_docs_folder(text) or (named is not None and named.search(text)))
    )
    return sorted(set(found) - READS_NO_DOCUMENT)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("suite", choices=("tests",))
    files = docs_reading_tests(parser.parse_args(argv).suite)
    if not files:
        print("no test file reads a docs folder: an empty list would run the whole suite", file=sys.stderr)
        return 1
    print("\n".join(files))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
