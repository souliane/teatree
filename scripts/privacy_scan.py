"""Scan text (typically a git diff) for privacy-sensitive patterns.

Used by retro, fast-push and the merge-message gate.

Stdlib-only so callers can run it with Python 3.13+ and the checkout's ``src``
on ``PYTHONPATH`` without installing third-party packages.

Exit codes:

* ``0`` — clean (no findings), or ``--no-strict`` regardless of findings.
* ``2`` — unreadable input or a required diff detector could not finish.
* :data:`PRIVACY_FINDINGS_EXIT_CODE` (``3``) — genuine findings present in
    strict mode. A DEDICATED code, distinct from the generic Python exception code
    (``1``) and the argparse usage-error code (``2``), so a caller can tell a finding
    from a crash. Gate callers refuse on both.

``--private-destination`` is for a caller that proved the text goes to a private
destination: the email, home-path, IP and host-name detectors are skipped there, and
credentials are still scanned.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from teatree.hooks.commit_objects import decode_robust
from teatree.hooks.pushed_text import (
    PRIVACY_FINDINGS_EXIT_CODE,
    DetectorError,
    Finding,
    diff_findings,
    directory_findings,
    file_findings,
    text_findings,
)

_UNREADABLE_INPUT_EXIT_CODE = 2


def _location(finding: Finding) -> str:
    """Locatable position of a finding: ``<file>:N`` in a directory scan, else ``line N``."""
    file = finding.get("file")
    return f"{file}:{finding['line']}" if file else f"line {finding['line']}"


def _plain_summary(findings: list[Finding]) -> str:
    """Deterministic plain-text findings summary for non-TTY callers.

    Stable, greppable, line-oriented (one finding per line: location, category,
    redacted match). Consumed verbatim by the pre-push gate's refusal message and
    by any scripted caller of ``t3 tool privacy-scan``.
    """
    if not findings:
        return "Privacy scan: clean (0 findings)"
    header = f"Privacy scan: {len(findings)} finding(s)"
    rows = [f"  {_location(f)}: {f['category']}: {f['match']}" for f in findings]
    return "\n".join([header, *rows])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scan text for privacy-sensitive patterns.")
    parser.add_argument("input_file", nargs="?", default="-", help="File to scan (- for stdin, or a file path)")
    parser.add_argument(
        "--strict",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Strict mode (exit non-zero on any finding). Use --no-strict for warnings only.",
    )
    parser.add_argument("--json", action="store_true", dest="json_output", help="Output as JSON")
    parser.add_argument("--text", action="store_true", help="Scan every line of stdin as prose, not as a unified diff")
    parser.add_argument(
        "--private-destination",
        action="store_true",
        help="The text goes to a proven-private destination: skip the email, home-path, IP and host-name detectors",
    )
    return parser


def _findings(args: argparse.Namespace) -> list[Finding]:
    if args.input_file == "-":
        text = decode_robust(sys.stdin.buffer.read())
        scan = text_findings if args.text else diff_findings
        return scan(text, private_destination=args.private_destination)
    target = Path(args.input_file)
    if target.is_dir():
        return directory_findings(target, private_destination=args.private_destination)
    return file_findings(target, private_destination=args.private_destination)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        all_findings = _findings(args)
    except OSError as exc:
        print(f"privacy scan: cannot read {args.input_file}: {exc.strerror}", file=sys.stderr)
        return _UNREADABLE_INPUT_EXIT_CODE
    except DetectorError as exc:
        print(f"privacy scan: {exc}", file=sys.stderr)
        return _UNREADABLE_INPUT_EXIT_CODE
    all_findings.sort(key=lambda f: (str(f.get("file", "")), int(f["line"])))
    print(json.dumps(all_findings, indent=2) if args.json_output else _plain_summary(all_findings))
    return PRIVACY_FINDINGS_EXIT_CODE if all_findings and args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
