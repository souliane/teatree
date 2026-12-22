import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.worker_handover import HandoverRefusedError, WorkerHandover

_NAME = "worker-handover-test"
_READER_NAMESPACE = "pid:[4026531836]"


def _holder_record(directory: Path, *, namespace: str) -> Path:
    path = directory / "holder.pid"
    context = {"pid_namespace": namespace, "hostname": "host", "role": "worker"}
    path.write_text(f"{os.getpid()}\n{json.dumps(context)}\n", encoding="utf-8")
    return path


@contextmanager
def _flock_held(path: Path) -> Iterator[None]:
    with path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


@pytest.fixture(autouse=True)
def _reader_in_a_known_namespace() -> Iterator[None]:
    with patch("teatree.core.loop_lease_liveness.reader_pid_namespace", return_value=_READER_NAMESPACE):
        yield


def test_a_live_holder_in_this_namespace_is_accepted(tmp_path: Path) -> None:
    path = _holder_record(tmp_path, namespace=_READER_NAMESPACE)

    with _flock_held(path):
        assert WorkerHandover._holder(path, _NAME) == os.getpid()


@pytest.mark.parametrize("recorded", ["pid:[4026532000]", ""], ids=["foreign", "unrecorded"])
def test_a_holder_whose_namespace_is_not_proven_to_be_ours_is_refused(tmp_path: Path, recorded: str) -> None:
    path = _holder_record(tmp_path, namespace=recorded)

    with _flock_held(path), pytest.raises(HandoverRefusedError, match="no live, attributable holder"):
        WorkerHandover._holder(path, _NAME)
