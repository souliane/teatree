"""Merge the shards' recorded durations into the committed per-file durations, and decide whether to refresh.

Each shard of a refresh run stores the seconds of the tests it ran, one entry per test id, and uploads that file. This
script sums those entries per test file, layers them over the committed durations file and decides, from the drift
against it, whether the refresh is worth a pull request: only when the set of test files changed or the total time
moved past a threshold, so timing jitter alone opens none.

A leg that failed, timed out or was cancelled is expected, not fatal: recording is a measurement, and stale durations
are what unbalance the split. A leg that uploaded nothing, or a slice that records no test, is named and contributes
nothing. The fresh files are layered over the committed ones, never replace them, so a leg that died part-way cannot
remove a test file that is still in the tree; a file gone from the tree is pruned.

Exit 0 once something was merged; the verdict is written as ``refresh=true|false`` to ``$GITHUB_OUTPUT`` (and
stdout). Exit 1 when no leg recorded anything. Invalid input, including a corrupt slice or committed file, exits 2
before writing the refreshed times.
"""

import argparse
import dataclasses
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

from teatree.quality.durations_file import DURATIONS_PATH, DurationsUnreadableError, read_durations

DRIFT_RATIO_THRESHOLD = 0.15


@dataclasses.dataclass(frozen=True)
class ShardMerge:
    fresh: dict[str, float]
    missing: list[Path]
    unrecorded: list[Path]


def seconds_per_file(recorded: dict[str, float]) -> dict[str, float]:
    per_file: defaultdict[str, float] = defaultdict(float)
    for test_id, seconds in recorded.items():
        per_file[test_id.partition("::")[0]] += seconds
    return {path: round(seconds, 1) for path, seconds in per_file.items()}


def merge_slices(paths: list[Path]) -> ShardMerge:
    fresh: dict[str, float] = {}
    missing: list[Path] = []
    unrecorded: list[Path] = []
    for path in paths:
        if not path.exists():
            missing.append(path)
        elif recorded := read_durations(path):
            fresh.update(seconds_per_file(recorded))
        else:
            unrecorded.append(path)
    return ShardMerge(fresh=fresh, missing=missing, unrecorded=unrecorded)


def prune_absent_files(durations: dict[str, float], *, root: Path) -> tuple[dict[str, float], list[str]]:
    kept = {path: seconds for path, seconds in durations.items() if (root / path).is_file()}
    return kept, sorted(durations.keys() - kept.keys())


@dataclasses.dataclass(frozen=True)
class RefreshDecision:
    should_refresh: bool
    reason: str


def decide_refresh(
    committed: dict[str, float], merged: dict[str, float], *, threshold: float = DRIFT_RATIO_THRESHOLD
) -> RefreshDecision:
    added, removed = merged.keys() - committed.keys(), committed.keys() - merged.keys()
    if added or removed:
        return RefreshDecision(True, f"test files changed: +{len(added)} / -{len(removed)}")
    drift = sum(abs(merged[path] - committed[path]) for path in committed) / (sum(committed.values()) or 1.0)
    if drift > threshold:
        return RefreshDecision(True, f"total duration drift {drift:.1%} > {threshold:.0%}")
    return RefreshDecision(False, f"within threshold (drift {drift:.1%}, no test file added or removed)")


def write_durations(path: Path, durations: dict[str, float]) -> None:
    path.write_text(json.dumps(durations, sort_keys=True, indent=1) + "\n", encoding="utf-8")


def emit_verdict(decision: RefreshDecision) -> None:
    line = f"refresh={'true' if decision.should_refresh else 'false'}"
    print(line)
    if github_output := os.environ.get("GITHUB_OUTPUT"):
        with Path(github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"{line}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path())
    parser.add_argument("slices", type=Path, nargs="+")
    args = parser.parse_args(argv)

    durations_path = args.root / DURATIONS_PATH
    try:
        committed = read_durations(durations_path)
        merge = merge_slices(args.slices)
    except DurationsUnreadableError as exc:
        print(exc, file=sys.stderr)
        return 2
    for path in merge.missing:
        print(f"warning: {path} was not uploaded: that leg recorded nothing.", file=sys.stderr)
    for path in merge.unrecorded:
        print(f"warning: {path} records no test: that leg recorded nothing.", file=sys.stderr)
    if not merge.fresh:
        print(
            "error: no leg recorded any duration; the upload broke. The committed file is unchanged.", file=sys.stderr
        )
        return 1

    merged, pruned = prune_absent_files({**committed, **merge.fresh}, root=args.root)
    if not merged:
        print(f"error: no recorded test file resolves under {args.root.resolve()}: the root is wrong.", file=sys.stderr)
        return 2
    decision = decide_refresh(committed, merged)
    delivered = len(args.slices) - len(merge.missing) - len(merge.unrecorded)
    print(
        f"merged {delivered}/{len(args.slices)} shard slices: {len(committed)} -> {len(merged)} test files "
        f"({len(pruned)} pruned as gone from the tree); refresh: {decision.should_refresh} ({decision.reason})."
    )
    if decision.should_refresh:
        write_durations(durations_path, merged)
    emit_verdict(decision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
