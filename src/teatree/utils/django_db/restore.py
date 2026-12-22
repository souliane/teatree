"""Check a local project dump with the same format inspection used immediately before database replacement."""

import sys
from pathlib import Path
from typing import TextIO

from teatree.utils.db import InvalidDumpError, is_archive_dump


def validate_dump(dump_path: Path, *, output: TextIO | None = None) -> bool:
    try:
        is_archive_dump(str(dump_path))
    except InvalidDumpError as exc:
        (output or sys.stdout).write(f"  WARNING: Skipping dump: {exc}\n")
        return False
    return True
