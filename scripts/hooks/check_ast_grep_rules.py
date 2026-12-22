"""Blocking gate: the fork's own ast-grep rules (``.ast-grep/blocking``) find nothing in the fork's own tree.

Core's ``check_regression_rules.py`` scans core's tree; this scans the tree it is run from, through the same
pinned engine, and fails loud (exit 2) when the engine is unavailable or the tree declares no rules, rather than passing
without a scan.
"""

import sys
from pathlib import Path

from teatree.quality.regression_scan import AstGrepUnavailableError, NoBlockingRulesError, scan_findings

REPO_ROOT = Path(__file__).resolve().parents[2]


def main(root: Path = REPO_ROOT) -> int:
    try:
        findings = scan_findings(root / ".ast-grep" / "blocking", root=root)
    except (AstGrepUnavailableError, NoBlockingRulesError) as exc:
        sys.stderr.write(f"ast-grep rules could not run: {exc}\n")
        return 2
    for finding in findings:
        sys.stderr.write(f"{finding['check_id']}  {finding['path']}:{finding['start']['line'] + 1}\n")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
