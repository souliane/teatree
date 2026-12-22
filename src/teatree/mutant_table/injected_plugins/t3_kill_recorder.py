import os
import re
from pathlib import Path

import pytest
from mutmut.mutation.trampoline import get_mutant_under_test

_LOG = Path(os.environ["FACTORY_KILL_LOG"])
_PARAMS = re.compile(r"\[.*\]$")
_NOT_A_MUTANT = {"", "stats", "fail"}


def _node(nodeid: str) -> str:
    return _PARAMS.sub("", nodeid.removeprefix("mutants/"))


def _mutant() -> str:
    label = os.environ.get("FACTORY_MUTANT_LABEL")
    if label:
        return label
    return get_mutant_under_test()


def _append(line: str) -> None:
    with _LOG.open("a", encoding="utf-8") as log:
        log.write(line + "\n")


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when == "call" and report.passed:
        _append(f"ran\t{_node(report.nodeid)}")
    elif report.failed and report.when in {"setup", "call"}:
        mutant = _mutant()
        _append(f"ran\t{_node(report.nodeid)}")
        if mutant not in _NOT_A_MUTANT:
            _append(f"{mutant}\t{_node(report.nodeid)}")
