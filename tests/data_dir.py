"""Point the data directory at a folder of the test's own."""

from pathlib import Path

import pytest

from teatree import paths


def redirect_data_dir(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    # setitem, not setattr: DATA_DIR is lazy, so setattr's undo would pin the resolved path for later tests
    monkeypatch.setitem(vars(paths), "DATA_DIR", directory)
