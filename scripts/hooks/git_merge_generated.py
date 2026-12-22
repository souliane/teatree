"""Git merge driver for generated docs: merge like git, and say the page needs regenerating.

``.gitattributes`` marks the generated pages ``merge=generated``; ``teatree.cli.setup.git_merge_driver`` registers this
script as that driver in each checkout. A merge driver runs before git writes any of the merge result, so it cannot
regenerate from the merged tree: a generator run here would rebuild the local side and record it as a clean merge,
dropping the other side's entries. So the driver merges with git's own three-way merge (``git merge-file``),
exactly as an unregistered checkout would, and writes one line on stderr saying the page needs regenerating.

Git calls it as ``driver %O %A %B %P``: the base, ours (merged in place), theirs, and the path in the work tree.
"""

import subprocess
import sys

_EXPECTED_ARGC = 4
# `git merge-file` exits with the number of conflicts it left; above this it did not merge at all.
_MAX_CONFLICT_EXIT = 127
REGENERATE_COMMAND = "uv run prek run --all-files"


def regeneration_advisory(pathname: str) -> str:
    return (
        f"git_merge_generated: {pathname} was merged as text; a merge driver runs before the merged tree exists, so "
        f"it cannot regenerate the page. After this merge, run `{REGENERATE_COMMAND}` and commit the result.\n"
    )


def _textual_merge(base: str, ours_output: str, theirs: str) -> int:
    result = subprocess.run(
        ["git", "merge-file", "-L", "ours", "-L", "base", "-L", "theirs", ours_output, base, theirs],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return 0
    if not 0 < result.returncode <= _MAX_CONFLICT_EXIT:
        sys.stderr.write(result.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < _EXPECTED_ARGC:
        sys.stderr.write("git_merge_generated: expected `%O %A %B %P` arguments\n")
        return 2
    base, ours_output, theirs, pathname = args[:_EXPECTED_ARGC]
    sys.stderr.write(regeneration_advisory(pathname))
    return _textual_merge(base, ours_output, theirs)


if __name__ == "__main__":
    sys.exit(main())
