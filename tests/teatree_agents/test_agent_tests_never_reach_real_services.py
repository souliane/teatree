# test-path: cross-cutting
# Pins the tests/teatree_agents conftest guards; the code they protect is spread over several agent modules.
"""Tests under tests/teatree_agents cannot run the real `pass`."""

import os
from pathlib import Path

import pytest

from teatree.utils.secrets import SecretNotFoundError, read_pass_required, write_pass

_ENTRY = "teatree/test/never-stored"


@pytest.fixture
def fake_pass_on_the_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    marker = tmp_path / "pass-was-run"
    binary = tmp_path / "bin"
    binary.mkdir()
    fake = binary / "pass"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\necho not-a-real-secret\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary}{os.pathsep}{os.environ['PATH']}")
    return marker


def test_a_pass_binary_on_the_path_is_never_run_by_a_read(fake_pass_on_the_path: Path) -> None:
    with pytest.raises(SecretNotFoundError):
        read_pass_required(_ENTRY)

    assert not fake_pass_on_the_path.exists()


def test_a_pass_binary_on_the_path_is_never_run_by_a_write(fake_pass_on_the_path: Path) -> None:
    write_pass(_ENTRY, "value")
    assert not fake_pass_on_the_path.exists()
