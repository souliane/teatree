"""Pre-commit + CI gate: forbid opaque Slack/forge IDs in core.

A real-shaped channel/DM/user/app/team id (``C0``/``D0``/``U0``/``A0``/``T0``) is an
internal reference that carries no dictionary word. A synthetic-placeholder allowlist
(``teatree.hooks.opaque_id``) keeps fixtures/examples from tripping.

Exit codes: ``0`` clean, ``1`` a real-shaped opaque id appears in the scan.
"""

import argparse
import subprocess
import sys
from pathlib import Path

from teatree.hooks.opaque_id import find_opaque_ids

_FINDINGS_EXIT_CODE = 1


# Roots that must stay generic. Expanded beyond ``src/teatree``/``docs`` to
# every place real leaks lived: skills, agents, top-level docs, tests,
# scripts (#fix6).
SCAN_ROOTS: tuple[str, ...] = (
    "src/teatree",
    "docs",
    "skills",
    "agents",
    "tests",
    "scripts",
)

# Top-level single files scanned in addition to the directory roots.
SCAN_FILES: tuple[str, ...] = (
    "README.md",
    "AGENTS.md",
)

# Path globs scanned files must match (case-sensitive, suffix only).
TEXT_SUFFIXES: tuple[str, ...] = (
    ".py",
    ".md",
    ".rst",
    ".txt",
    ".html",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
    ".sh",
    ".ts",
    ".js",
)

# The opaque-ID detector's OWN tests necessarily carry real-shaped ids to
# prove the gate trips — exempting them by path lets the rule document
# itself without self-tripping.
# The per-line ``leak-scan:allow`` marker (teatree.hooks.opaque_id) covers
# any one-off legitimate example elsewhere.
_EXEMPT_PATH_SUFFIXES: tuple[str, ...] = (
    "tests/teatree_hooks/test_opaque_id.py",
    "tests/test_no_overlay_leak_hook.py",
    "tests/teatree_hooks/test_privacy_scan_script.py",
)


def _path_is_exempt(path: Path) -> bool:
    posix = path.as_posix()
    return any(posix.endswith(suffix) for suffix in _EXEMPT_PATH_SUFFIXES)


def _staged_files() -> list[Path]:
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [Path(line) for line in result.stdout.splitlines() if line.strip()]


def _walk_roots() -> list[Path]:
    paths: list[Path] = []
    for root in SCAN_ROOTS:
        root_path = Path(root)
        if root_path.is_dir():
            paths.extend(p for p in root_path.rglob("*") if p.is_file())
    paths.extend(Path(f) for f in SCAN_FILES if Path(f).is_file())
    return paths


def _is_in_scan_roots(path: Path) -> bool:
    return any(str(path).startswith(f"{root}/") for root in SCAN_ROOTS) or str(path) in SCAN_FILES


def _scan(paths: list[Path]) -> list[tuple[Path, int, str]]:
    findings: list[tuple[Path, int, str]] = []
    for path in paths:
        if path.suffix not in TEXT_SUFFIXES or not path.is_file() or _path_is_exempt(path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            findings.extend((path, lineno, repr(opaque)) for opaque in find_opaque_ids(line))
    return findings


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Refuse opaque Slack/forge ids in core.")
    parser.add_argument("files", nargs="*")
    file_args = parser.parse_args(argv).files

    if file_args:
        paths = [Path(p) for p in file_args if _is_in_scan_roots(Path(p))]
    else:
        # Pre-commit invocation without args + CI invocation: walk the tree.
        staged = [p for p in _staged_files() if _is_in_scan_roots(p)]
        paths = staged or _walk_roots()

    findings = _scan(paths)
    if not findings:
        return 0

    print("Overlay-leak gate: opaque ids found in core.")
    print()
    for path, lineno, ref in findings:
        print(f"  {path}:{lineno}: {ref}")
    print()
    print("Scrub the opaque ids.")
    return _FINDINGS_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
