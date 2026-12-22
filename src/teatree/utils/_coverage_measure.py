"""Read a coverage artifact from its project directory and emit the requested percentages."""

import io
import json
import os
import sys
from pathlib import Path

from coverage import Coverage, CoverageData
from coverage.exceptions import CoverageException


def _module_percent(cov: Coverage, measured_file: str) -> float | None:
    try:
        _, statements, _, missing, _ = cov.analysis2(measured_file)
    except CoverageException:
        return None
    return 100 * (len(statements) - len(missing)) / len(statements) if statements else None


def measure(config: str, artifact: str, paths: list[str]) -> tuple[float | None, dict[str, float | None]]:
    source = CoverageData(basename=artifact)
    cov = Coverage(config_file=config, data_file=None)
    cov.set_option("run:relative_files", value=False)
    try:
        source.read()
        data = cov.get_data()
        data.update(source, map_path=os.path.abspath)
        files = {Path(file).resolve(): file for file in data.measured_files()}
    except CoverageException:
        return None, {}
    modules = {path: _module_percent(cov, file) for path in paths if (file := files.get(Path(path).resolve()))}
    try:
        return cov.report(file=io.StringIO()), modules
    except CoverageException:
        return None, modules


if __name__ == "__main__":
    sys.stdout.write(json.dumps(measure(sys.argv[1], sys.argv[2], json.load(sys.stdin))) + "\n")
