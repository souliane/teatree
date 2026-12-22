"""How many core shards CI runs, and the refusal of a run some shard left out of.

``shards`` prints the number of core shards, the one value every shard runner and the CI matrix read.

``complete`` refuses a partial run before the combiner judges it: every numbered shard needs a readable junit report
with executed tests and, when the shards measured coverage, a coverage file with measurements. Together the reports
must record at least ``MIN_CORE_TESTS`` tests.
"""

import argparse
import sys
from collections import Counter
from pathlib import Path

from coverage import CoverageData
from coverage.exceptions import DataError
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

CORE_SUITE = "pytest-core"
CORE_SHARDS = 20
#: Fewer tests than this in the reports means a shard stopped early (the suite holds about 75,000).
MIN_CORE_TESTS = 70_000


class InvalidJUnitReportError(Exception):
    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"unreadable junit report at {path}: {reason}")


def _test_count(report: Path) -> int:
    try:
        cases = ElementTree.parse(report).getroot().findall(".//testcase")
    except (OSError, ValueError, ElementTree.ParseError, DefusedXmlException) as error:
        raise InvalidJUnitReportError(report, str(error)) from error
    if not any(case.find("skipped") is None for case in cases):
        raise InvalidJUnitReportError(report, "no executed tests")
    return len(cases)


def _shard_files(paths: list[Path], template: str) -> list[str]:
    expected = Counter(template.format(group) for group in range(1, CORE_SHARDS + 1))
    found = Counter(path.name for path in paths if path.is_file())
    return [
        *(f"not a regular file: {path.name}" for path in paths if not path.is_file()),
        *(f"missing {name}" for name in sorted(expected - found)),
        *(f"unexpected {name}" for name in sorted(found - expected)),
    ]


def _has_coverage(path: Path) -> bool:
    data = CoverageData(basename=str(path))
    try:
        data.read()
        return bool(data.measured_files())
    except (DataError, OSError):
        return False


def complete(reports: list[Path], coverage: list[Path] | None) -> int:
    problems = _shard_files(reports, "report.{}.xml")
    if coverage is not None:
        problems += _shard_files(coverage, "coverage.{}")
        problems += [
            f"no readable coverage in {path.name}" for path in coverage if path.is_file() and not _has_coverage(path)
        ]
    tests = 0
    for report in reports:
        if report.is_file():
            try:
                tests += _test_count(report)
            except InvalidJUnitReportError as error:
                problems.append(str(error))
    if tests < MIN_CORE_TESTS:
        problems.append(f"{tests} tests in the reports, at least {MIN_CORE_TESTS} expected")
    if problems:
        print("a partial run: " + "; ".join(problems), file=sys.stderr)
        return 1
    print(f"{CORE_SHARDS} shards reported {tests} tests")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    completing = commands.add_parser("complete")
    completing.add_argument("--reports", type=Path, nargs="+", required=True)
    completing.add_argument("--coverage", type=Path, nargs="+")
    commands.add_parser("shards")
    args = parser.parse_args(argv)
    if args.command == "shards":
        print(CORE_SHARDS)
        return 0
    return complete(args.reports, args.coverage)


if __name__ == "__main__":
    sys.exit(main())
