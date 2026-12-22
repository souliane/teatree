"""Compute missing changed lines in the measured checkout, where coverage resolves its config and filenames."""

import json
import sys
from os import EX_DATAERR
from pathlib import Path

from coverage import Coverage
from coverage.exceptions import CoverageException, DataError


def _read_coverage(artifact: str, *, relative_files: bool) -> Coverage:
    reader = Coverage(data_file=artifact)
    reader.set_option("run:relative_files", relative_files)
    try:
        reader.load()
    except (TypeError, ValueError) as exc:
        raise DataError(str(exc)) from exc
    return reader


def missing_lines(artifact: str, added: dict[str, list[int]]) -> dict[str, list[int]]:
    absolute = _read_coverage(artifact, relative_files=False)
    measured = absolute.get_data().measured_files()
    relative = _read_coverage(artifact, relative_files=True)

    findings = {}
    for path, lines in added.items():
        source = str(Path(path).resolve())
        readers = [relative] if path in measured else []
        if source in measured or not readers:
            readers.append(absolute)
        missing = set(lines)
        for reader in readers:
            try:
                missing.intersection_update(reader.analysis2(source)[3])
            except (CoverageException, OSError):
                continue
        if missing:
            findings[path] = sorted(missing)
    return findings


def _main() -> int:
    added = json.load(sys.stdin)
    try:
        uncovered = missing_lines(sys.argv[1], added)
    except (DataError, OSError) as exc:
        sys.stderr.write(f"{exc}\n")
        return EX_DATAERR
    sys.stdout.write(f"{json.dumps(uncovered)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
