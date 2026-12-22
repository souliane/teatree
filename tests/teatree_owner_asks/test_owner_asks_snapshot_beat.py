"""The worker's beat republishes the owner-ask snapshot once it is a minute old, and not before."""

import datetime as dt
import json
import time
from pathlib import Path

from teatree.loops.worker_beats import run_worker_beats
from teatree.owner_asks import snapshot
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase


def _age(seconds: float) -> None:
    target = snapshot.path()
    document = json.loads(target.read_text(encoding="utf-8"))
    document["written_at"] = time.time() - seconds
    target.write_text(json.dumps(document), encoding="utf-8")


def _written_at() -> float:
    return float(json.loads(Path(snapshot.path()).read_text(encoding="utf-8"))["written_at"])


class TestTheWorkerBeatKeepsTheSnapshotFresh(OwnerWithTheLoopOnTestCase):
    def test_a_snapshot_that_is_not_there_is_published(self) -> None:
        snapshot.path().unlink(missing_ok=True)

        run_worker_beats()

        assert time.time() - _written_at() < 30

    def test_a_snapshot_a_minute_old_is_published_again(self) -> None:
        snapshot.publish_current(dt.datetime.now(dt.UTC))
        _age(75)

        run_worker_beats()

        assert time.time() - _written_at() < 30

    def test_a_snapshot_half_a_minute_old_is_left_alone(self) -> None:
        snapshot.publish_current(dt.datetime.now(dt.UTC))
        _age(30)
        before = _written_at()

        run_worker_beats()

        assert _written_at() == before
