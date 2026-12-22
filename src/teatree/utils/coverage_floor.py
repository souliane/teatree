"""Coverage floor inspection — overall ``fail_under`` plus per-module floors.

Reads ``[tool.coverage.report] fail_under`` and ``[tool.teatree.coverage]
per_module_floors`` from ``pyproject.toml`` and combines them with the most
recent ``.coverage`` data file to produce a :class:`CoverageReport` the CLI
and tests can act on.

The selected project's configuration controls source paths, report filters and
rounding. The overall verdict follows coverage.py, including its exact 100%
requirement. Per-module floors compare each file's measured line percentage
directly with its configured threshold. Missing or unreadable data fails the gate.
"""

import json
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import TypedDict

from teatree.utils.run import run_checked


class ModuleCoverageDict(TypedDict):
    path: str
    floor: float
    percent: float | None


class CoverageReportDict(TypedDict):
    overall_percent: float | None
    overall_floor: float
    modules: list[ModuleCoverageDict]
    passes: bool


@dataclass(frozen=True)
class ModuleCoverage:
    path: str
    floor: float
    percent: float | None

    def passes(self) -> bool:
        return self.percent is not None and self.percent >= self.floor

    def to_dict(self) -> ModuleCoverageDict:
        return {"path": self.path, "floor": self.floor, "percent": self.percent}


@dataclass(frozen=True)
class CoverageReport:
    overall_percent: float | None
    overall_floor: float
    module_results: list[ModuleCoverage] = field(default_factory=list)
    #: ``[tool.coverage.report] precision`` — the digits coverage.py rounds to before
    #: comparing against ``fail_under``. Rounding to fewer digits here would report a
    #: PASS on a total the run that enforces the floor rejects.
    precision: int = 0

    def overall_passes(self) -> bool:
        if self.overall_percent is None:
            return False
        # The CLI imports this module at startup. Load coverage.py only when evaluating a measurement.
        results = import_module("coverage.results")
        return not results.should_fail_under(self.overall_percent, self.overall_floor, self.precision)

    def passes(self) -> bool:
        return self.overall_passes() and all(m.passes() for m in self.module_results)

    def failed_modules(self) -> list[ModuleCoverage]:
        return [m for m in self.module_results if not m.passes()]

    def to_dict(self) -> CoverageReportDict:
        return {
            "overall_percent": self.overall_percent,
            "overall_floor": self.overall_floor,
            "modules": [m.to_dict() for m in self.module_results],
            "passes": self.passes(),
        }


def _load_pyproject(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def load_overall_floor(pyproject_path: Path) -> float:
    data = _load_pyproject(pyproject_path)
    return float(data["tool"]["coverage"]["report"]["fail_under"])


def load_report_precision(pyproject_path: Path) -> int:
    data = _load_pyproject(pyproject_path)
    return int(data.get("tool", {}).get("coverage", {}).get("report", {}).get("precision", 0))


def load_per_module_floors(pyproject_path: Path) -> dict[str, float]:
    data = _load_pyproject(pyproject_path)
    teatree_cov = data.get("tool", {}).get("teatree", {}).get("coverage", {})
    entries = teatree_cov.get("per_module_floors", [])
    return {entry["path"]: float(entry["floor"]) for entry in entries}


def measure_coverage(
    pyproject_path: Path,
    coverage_data_file: Path,
    per_module_floors: Mapping[str, float] | None = None,
) -> CoverageReport:
    overall_floor = load_overall_floor(pyproject_path)
    precision = load_report_precision(pyproject_path)
    floors = per_module_floors if per_module_floors is not None else load_per_module_floors(pyproject_path)

    if not coverage_data_file.exists():
        return CoverageReport(overall_percent=None, overall_floor=overall_floor, module_results=[], precision=precision)

    # coverage.py resolves stored relative filenames, source roots and report patterns against its working directory.
    # Run the reader in the selected project without changing the caller's process-wide directory.
    result = run_checked(
        [
            sys.executable,
            str(Path(__file__).with_name("_coverage_measure.py")),
            str(pyproject_path.resolve()),
            str(coverage_data_file.resolve()),
        ],
        cwd=pyproject_path.resolve().parent,
        stdin_text=json.dumps(list(floors)),
    )
    overall, measured = json.loads(result.stdout)
    modules = [ModuleCoverage(path=path, floor=floor, percent=measured.get(path)) for path, floor in floors.items()]
    return CoverageReport(
        overall_percent=overall, overall_floor=overall_floor, module_results=modules, precision=precision
    )
