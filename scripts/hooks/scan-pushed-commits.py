#!/usr/bin/env python3
"""The image's push gate: gitleaks over every pushed commit, with the image's own rules."""

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.stdin.read()
    try:
        from teatree.agent_sandbox.credential_scan import gate
    except ImportError as exc:
        print(f"the pushed commits could not be scanned: {sys.executable} imports no teatree ({exc})", file=sys.stderr)
        sys.exit(1)
    status, report = gate(os.environ, str(Path.cwd()))
    if report:
        print(report, file=sys.stderr)
    sys.exit(status)
