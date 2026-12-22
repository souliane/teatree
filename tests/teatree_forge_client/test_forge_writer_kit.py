"""The test kit leaves nothing patched and no directory behind when the writer fails to start."""

import tempfile
from pathlib import Path

import httpx
import pytest

import tests._forge_writer_kit as forge_writer_kit
from teatree.forge_client.pool import api as pooled_http
from teatree.forge_writer import views


def _patched_callables() -> dict[str, object]:
    return {
        "views.bot_tokens": views.bot_tokens,
        "views.write_guard": views.write_guard,
        "pooled_http.request": pooled_http.request,
        "httpx.post": httpx.post,
    }


def test_a_failed_start_restores_every_patched_callable_and_removes_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    monkeypatch.setattr(forge_writer_kit, "_UnixWsgiServer", _raise_cannot_bind)
    before = _patched_callables()

    with pytest.raises(OSError, match="cannot bind"), forge_writer_kit.writer_on_socket(tokens=object()):
        pytest.fail("the writer must not start")

    assert _patched_callables() == before
    assert list(temp_root.iterdir()) == []


def _raise_cannot_bind(*_: object) -> None:
    msg = "cannot bind"
    raise OSError(msg)
