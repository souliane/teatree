"""Assign test files to CI shards before pytest collection, longest recorded duration first.

Dealing files before collection keeps each shard from importing the whole suite.
Paths are repository-relative so discovery, recorded durations and pytest use the same keys.
An unrecorded test file weighs the mean recorded file among those dealt, since the deal and the share both add
weights; an unrecorded module that holds no test weighs nothing.
Missing or empty measurements prevent assignment. Exit 2 reports unusable input.
The default output lists the group's relative paths, one per line. --matrix prints all group numbers as JSON.
"""

import argparse
import json
import statistics
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.quality.durations_file import DURATIONS_PATH, DurationsUnreadableError, read_durations
from teatree.quality.test_path_mirror import is_test_file


def file_weights(files: Iterable[str], durations: Mapping[str, float]) -> dict[str, float]:
    recorded: defaultdict[str, float] = defaultdict(float)
    for node_id, seconds in durations.items():
        recorded[node_id.partition("::")[0]] += seconds
    dealt = list(files)
    mean = statistics.fmean([recorded[path] for path in dealt if path in recorded] or recorded.values())
    return {path: recorded.get(path, mean if is_test_file(Path(path)) else 0.0) for path in dealt}


@dataclass(frozen=True)
class ShardAssignment:
    groups: tuple[tuple[str, ...], ...]

    @classmethod
    def build(cls, files: Iterable[str], durations: Mapping[str, float], splits: int) -> "ShardAssignment":
        weights = file_weights(files, durations)
        loads = [0.0] * splits
        members: list[list[str]] = [[] for _ in range(splits)]
        for path in sorted(weights, key=lambda path: (-weights[path], path)):
            lightest = loads.index(min(loads))
            loads[lightest] += weights[path]
            members[lightest].append(path)
        return cls(tuple(tuple(sorted(group)) for group in members))


def test_files(root: Path) -> list[str]:
    # A conftest named on the command line under --doctest-modules is re-imported as module `conftest`
    # and collides with another directory's; pytest already loads it as a plugin, and none holds a doctest.
    return [
        path.as_posix() for path in root.rglob("*.py") if "__pycache__" not in path.parts and path.name != "conftest.py"
    ]


def only(files: list[str], selection: Path | None) -> list[str]:
    """The files a merge request's test selection names, or every file when there is none."""
    if selection is None:
        return files
    selected = set(selection.read_text(encoding="utf-8").splitlines())
    return [path for path in files if path in selected]


def print_matrix(splits: int) -> int:
    if splits < 1:
        print(f"--splits {splits} holds no group", file=sys.stderr)
        return 2
    print(json.dumps({"group": list(range(1, splits + 1))}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path("tests"))
    parser.add_argument("--durations", type=Path, default=DURATIONS_PATH)
    parser.add_argument("--splits", type=int, required=True)
    parser.add_argument("--group", type=int)
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--only", type=Path)
    args = parser.parse_args(argv)

    if args.matrix:
        return print_matrix(args.splits)
    if args.group is None or not 1 <= args.group <= args.splits:
        print(f"--group {args.group} is outside 1..{args.splits}", file=sys.stderr)
        return 2
    try:
        durations = read_durations(args.durations)
    except DurationsUnreadableError as exc:
        print(exc, file=sys.stderr)
        return 2

    if not durations:
        problem = "holds no recorded test" if args.durations.exists() else "is missing"
        print(f"durations file {problem}: {args.durations}", file=sys.stderr)
        return 2

    selected = only(test_files(args.root), args.only)
    files = ShardAssignment.build(selected, durations, args.splits).groups[args.group - 1]
    if not files:
        print(
            f"group {args.group} of {args.splits} holds no file — an empty list would run the whole suite",
            file=sys.stderr,
        )
        return 2
    print("\n".join(files))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
