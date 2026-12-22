"""Hold the tree to the committed surface map (``evals/surface_map.yaml``).

``check`` fails when a tracked behaviour path is neither covered, mapped, a grader nor listed as uncovered, or when the
uncovered list grew past its base's. The base is ``--base-ref``, else the merge request's diff base
(``CI_MERGE_REQUEST_DIFF_BASE_SHA``), else the merge base with ``origin/main``. Diagnostics go to stderr; exit 1 is a
finding, 2 an unreadable map, git read or base.
"""

import argparse
import os
import sys
from pathlib import Path

from teatree.eval.changed_scenarios import REPO_ROOT
from teatree.eval.discovery import discover_core_specs
from teatree.eval.surface_map import (
    EXIT_FINDINGS,
    EXIT_UNREADABLE,
    MAP_RELATIVE_PATH,
    MapUnreadableError,
    SurfaceMap,
    findings,
)
from teatree.utils import git
from teatree.utils.run import CommandFailedError


def _default_base(repo_root: Path) -> str:
    return os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA") or git.merge_base(str(repo_root), "origin/main")


def _base_map(repo_root: Path, ref: str) -> SurfaceMap | None:
    if not git.run_strict(repo=str(repo_root), args=["ls-tree", "--name-only", ref, "--", MAP_RELATIVE_PATH]):
        return None
    return SurfaceMap.parse(git.run_strict_verbatim(repo=str(repo_root), args=["show", f"{ref}:{MAP_RELATIVE_PATH}"]))


def _check(surface: SurfaceMap, args: argparse.Namespace) -> int:
    base_ref = args.base_ref or _default_base(args.repo_root)
    base = _base_map(args.repo_root, base_ref)
    if base is None:
        print(f"no surface map at {base_ref}: the uncovered list starts here", file=sys.stderr)
    tracked = git.run_strict_verbatim(repo=str(args.repo_root), args=["ls-files", "-z"]).split("\0")[:-1]
    found = findings(surface, tracked, discover_core_specs(), base=base)
    if found:
        print(*found, sep="\n", file=sys.stderr)
    return EXIT_FINDINGS if found else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check")
    check.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    check.add_argument("--base-ref", help="Git ref whose map the uncovered list may not outgrow.")
    args = parser.parse_args(argv)
    try:
        return _check(SurfaceMap.load(args.repo_root / MAP_RELATIVE_PATH), args)
    except (MapUnreadableError, CommandFailedError) as error:
        print(f"surface map unreadable: {error}", file=sys.stderr)
        return EXIT_UNREADABLE


if __name__ == "__main__":
    raise SystemExit(main())
