#!/usr/bin/env python3
"""Pre-commit + CI gate: forbid opaque Slack/forge IDs in the instance packages.

The scanned tree is ``teatree.instance_packages.INSTANCE_DIRS``. A real-shaped
channel/DM/user/app/team id (``C0``/``D0``/``U0``/``A0``/``T0``) is an internal
reference that should never be committed to source regardless of repo visibility.

The detection reuses teatree's shared matcher (``teatree.hooks.opaque_id``) via
the editable teatree dep — ONE matcher across the ecosystem, no body copy.
Synthetic placeholders and ``leak-scan:allow`` lines are exempt by that module.

Exit codes: 0 clean, 1 a real-shaped opaque id appears in the scanned tree.
"""

import sys
from pathlib import Path

from teatree.hooks.opaque_id import OPAQUE_ID_MARKER, find_opaque_ids
from teatree.instance_packages import INSTANCE_DIRS

_FINDINGS_EXIT_CODE = 1

SCAN_ROOTS: tuple[str, ...] = INSTANCE_DIRS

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
    ".tsx",
    ".js",
    ".mjs",
    ".cjs",
    ".patch",
    # An asset, but XML text: an id pasted into a <title>/<desc>/data- attribute reads
    # as a binary blob to a suffix list and ships unscanned.
    ".svg",
)


def _is_in_scan_roots(path: Path) -> bool:
    return any(str(path).startswith(f"{root}/") for root in SCAN_ROOTS)


def _walk_roots() -> list[Path]:
    paths: list[Path] = []
    for root in SCAN_ROOTS:
        root_path = Path(root)
        if root_path.is_dir():
            paths.extend(p for p in root_path.rglob("*") if p.is_file())
    return paths


def _scan(paths: list[Path]) -> list[tuple[Path, int, str, str]]:
    findings: list[tuple[Path, int, str, str]] = []
    for path in paths:
        if path.suffix not in TEXT_SUFFIXES or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            findings.extend((path, lineno, opaque, line.strip()) for opaque in find_opaque_ids(line))
    return findings


def main(argv: list[str]) -> int:
    file_args = [a for a in argv if not a.startswith("-")]
    paths = [Path(p) for p in file_args if _is_in_scan_roots(Path(p))] if file_args else _walk_roots()

    findings = _scan(paths)
    if not findings:
        return 0

    print("Overlay-leak gate: opaque Slack/forge IDs found in the instance packages.")
    print()
    for path, lineno, opaque, line in findings:
        print(f"  {path}:{lineno}: {opaque!r}")
        print(f"    {line}")
        print()
    print(f"Scrub the opaque ID, or mark a legitimate example with a '{OPAQUE_ID_MARKER}' line marker.")
    return _FINDINGS_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
