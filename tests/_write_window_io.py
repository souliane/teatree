"""Guarded I/O attempted while a transaction is open, recorded even where a caller swallowed the refusal."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

from teatree.box_probe import write_window_guard
from teatree.utils.thread_db import in_write_window


@contextmanager
def in_window_io() -> Iterator[list[str]]:
    seen: list[str] = []
    check = write_window_guard.check

    def recording(kind: str) -> None:
        if in_write_window():
            seen.append(kind)
        check(kind)

    with patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"), patch.object(write_window_guard, "check", recording):
        yield seen
