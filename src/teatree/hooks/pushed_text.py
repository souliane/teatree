"""Scan added text, commit messages and files selected for a push.

No marker lets a credential out: :data:`PRIVACY_MARKER` exempts its line from the personal and host detectors only.
"""

import stat
from collections.abc import Iterable, Iterator
from pathlib import Path

from teatree.hooks._diff_lines import DiffKind, DiffLine, iter_added_lines, iter_diff_lines
from teatree.hooks.commit_objects import decode_robust
from teatree.hooks.opaque_id import find_opaque_ids
from teatree.hooks.privacy_diff_comments import scan_diff_lines
from teatree.hooks.privacy_generic_detectors import PRIVACY_MARKER, PUBLIC_ONLY_CATEGORIES, generic_findings

type Finding = dict[str, str | int]

PRIVACY_FINDINGS_EXIT_CODE = 3
# Spelled in two parts so that this module adds no line carrying the marker it refuses.
SECRET_SCAN_MARKER = "gitleaks" + ":allow"
_DIFF_DETECTORS = (scan_diff_lines,)
_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".tox",
    }
)


def marked_paths(patch: str) -> list[str]:
    return sorted({line.path for line in iter_added_lines(patch) if line.path and SECRET_SCAN_MARKER in line.body})


def marker_refusal(path: str) -> str:
    return f"a line added in {path} carries the inline {SECRET_SCAN_MARKER} marker"


class DetectorError(Exception):
    pass


def _run_diff_detectors(lines: tuple[DiffLine, ...]) -> list[Finding]:
    findings: list[Finding] = []
    for detector in _DIFF_DETECTORS:
        try:
            hits = detector(lines)
        except Exception as exc:
            if isinstance(exc, MemoryError):
                raise
            message = f"required detector failed ({type(exc).__name__})"
            raise DetectorError(message) from exc
        findings.extend({"line": number, "category": category, "match": value} for number, category, value in hits)
    return findings


def _findings(lines: Iterable[tuple[int, str]], *, private_destination: bool) -> list[Finding]:
    findings: list[Finding] = []
    for number, line in lines:
        marked = PRIVACY_MARKER in line
        findings.extend(
            {"line": number, "category": hit.category, "match": hit.match}
            for hit in generic_findings(line, private_destination=private_destination)
            if not marked or hit.category not in PUBLIC_ONLY_CATEGORIES
        )
        findings.extend({"line": number, "category": "opaque_id", "match": opaque} for opaque in find_opaque_ids(line))
    return findings


def diff_findings(text: str, *, private_destination: bool) -> list[Finding]:
    lines = tuple(iter_diff_lines(text))
    selected = (
        (line.lineno, line.raw) for line in lines if line.kind in {DiffKind.ADDED, DiffKind.FILE, DiffKind.METADATA}
    )
    return _findings(selected, private_destination=private_destination) + _run_diff_detectors(lines)


def text_findings(text: str, *, private_destination: bool) -> list[Finding]:
    return _findings(enumerate(text.splitlines(), 1), private_destination=private_destination) + _run_diff_detectors(
        tuple(iter_diff_lines(text))
    )


def file_findings(path: Path, *, private_destination: bool) -> list[Finding]:
    return text_findings(decode_robust(path.read_bytes()), private_destination=private_destination)


def directory_findings(root: Path, *, private_destination: bool) -> list[Finding]:
    findings: list[Finding] = []
    for path in _regular_files(root):
        findings.extend(
            {**finding, "file": path.relative_to(root).as_posix()}
            for finding in file_findings(path, private_destination=private_destination)
        )
    return findings


def _regular_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.iterdir()):
        if path.name in _SKIP_DIR_NAMES:
            continue
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield from _regular_files(path)
        elif stat.S_ISREG(mode):
            yield path
