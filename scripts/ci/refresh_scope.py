"""Whether a lock refresh branch still changes only uv.lock and the pages ``.gitattributes`` marks generated.

``lock_delta.py`` ranks version moves and cannot see paths, so source pushed onto a refresh branch would read as a
plain lock refresh. Exit 0: every changed path is in scope. Exit 1: something else changed, printed. Exit 2: the diff
could not be read or is empty, so nothing vouches for the branch.

Run from the repository root: ``uv run python scripts/ci/refresh_scope.py --base <ref> --head <ref>``.
"""

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from teatree.quality.hand_written_loc import attribute_generated

LOCKFILE = "uv.lock"


def out_of_scope(paths: Sequence[str], repo: Path) -> list[str]:
    generated = attribute_generated(repo, paths)
    return sorted(path for path in paths if path != LOCKFILE and path not in generated)


def changed_paths(base: str, head: str) -> list[str]:
    # --no-renames: a rename into a generated folder must still report the path it removed.
    diff = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", f"{base}...{head}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [path for path in diff.stdout.split("\0") if path]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args(argv)
    try:
        paths = changed_paths(args.base, args.head)
    except subprocess.CalledProcessError as exc:
        print(f"::error::could not read the refresh diff {args.base}...{args.head}: {exc.stderr.strip()}")
        return 2
    if not paths:
        print(f"::error::the refresh diff {args.base}...{args.head} is empty")
        return 2
    escaping = out_of_scope(paths, Path.cwd())
    if not escaping:
        print(f"In scope: all {len(paths)} changed path(s) are uv.lock or generated pages.")
        return 0
    print(f"Out of scope: {len(escaping)} of {len(paths)} changed path(s) are neither uv.lock nor generated pages:")
    for path in escaping:
        print(f"  {path}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
