"""The corpus a one-home pin scans for a second copy of its home's wording."""

from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, python_files

_PROSE_FOLDERS = ("agents", "docs", "evals", "hooks", "output-styles", "skills", "src")
_PROSE_PATTERNS = ("*.md", "*.yaml", "*.toml")
_CODE_FOLDERS = ("src", "hooks", "scripts")


def flat(text: str) -> str:
    return " ".join(text.split()).casefold()


def scanned_files() -> list[Path]:
    files = [path for pattern in _PROSE_PATTERNS for path in REPO_ROOT.glob(pattern)]
    for folder in _PROSE_FOLDERS:
        files.extend(path for pattern in _PROSE_PATTERNS for path in (REPO_ROOT / folder).rglob(pattern))
    for folder in _CODE_FOLDERS:
        files.extend(python_files(REPO_ROOT / folder))
    return sorted(set(files))


def files_carrying(sentences: tuple[str, ...]) -> set[str]:
    return {
        path.relative_to(REPO_ROOT).as_posix()
        for path in scanned_files()
        if any(sentence in flat(path.read_text(encoding="utf-8")) for sentence in sentences)
    }
