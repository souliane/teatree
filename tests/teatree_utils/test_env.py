"""Tests for ``teatree.utils.env``: the per-context environment scope, and the process-wide ``patched_environ``."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.utils.env import (
    carrying_scope,
    child_directory,
    child_environment,
    environ,
    getenv,
    patched_environ,
    scope_directory,
    scoped_environ,
)

_PROBE = "T3_PATCHED_ENVIRON_PROBE"


def test_override_applied_inside_and_restored_after() -> None:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop(_PROBE, None)
        with patched_environ({_PROBE: "inside"}):
            assert os.environ[_PROBE] == "inside"
        assert _PROBE not in os.environ


def test_pre_existing_value_is_restored_not_dropped() -> None:
    with patch.dict(os.environ, {_PROBE: "original"}, clear=False):
        with patched_environ({_PROBE: "temporary"}):
            assert os.environ[_PROBE] == "temporary"
        assert os.environ[_PROBE] == "original"


def test_removed_key_is_dropped_inside_and_restored_after() -> None:
    with patch.dict(os.environ, {_PROBE: "present"}, clear=False):
        with patched_environ({}, remove=(_PROBE,)):
            assert _PROBE not in os.environ
        assert os.environ[_PROBE] == "present"


def test_state_restored_even_when_block_raises() -> None:
    boom = "boom"
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop(_PROBE, None)
        with pytest.raises(RuntimeError), patched_environ({_PROBE: "inside"}):
            raise RuntimeError(boom)
        assert _PROBE not in os.environ


def test_unrelated_key_survives() -> None:
    other = "T3_PATCHED_ENVIRON_UNRELATED"
    with patch.dict(os.environ, {other: "kept"}, clear=False):
        with patched_environ({_PROBE: "inside"}, remove=("VIRTUAL_ENV",)):
            assert os.environ[other] == "kept"
        assert os.environ[other] == "kept"


def test_a_scope_answers_for_its_own_context_and_never_writes_the_process_environment(tmp_path: Path) -> None:
    process_before = dict(os.environ)
    with (
        scoped_environ({_PROBE: "scoped"}, remove=("PATH",), directory=tmp_path),
        ThreadPoolExecutor(max_workers=1) as new_thread,
    ):
        here = (environ()[_PROBE], getenv(_PROBE), "PATH" in environ(), dict(os.environ) == process_before)
        for_a_child = (child_environment(None), child_directory(None), child_directory("sub"), scope_directory())
        bare = new_thread.submit(getenv, _PROBE).result()
        carried = new_thread.submit(carrying_scope(getenv), _PROBE).result()
        scoped = dict(environ())

    assert here == ("scoped", "scoped", False, True)
    assert for_a_child == (scoped, tmp_path, tmp_path / "sub", tmp_path)
    assert (bare, carried) == ("", "scoped")
    assert environ() is os.environ
