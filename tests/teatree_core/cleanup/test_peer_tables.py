"""The tables peer pods publish about themselves, and what a reader makes of a pod that does not answer.

The property under test is the failure DIRECTION: a peer that is silent, behind or unreadable is named and refuses the
read. Every case that gives a table goes through the peer's real publisher, so the request handshake is what is read.
"""

import json
import os
import time
from pathlib import Path

import pytest

from teatree.core.cleanup import peer_tables
from teatree.core.cleanup.peer_tables import (
    ABANDONED_AFTER_SECONDS,
    PeerReading,
    PodTable,
    publish,
    read_fresh,
    request_generation,
)
from teatree.core.cleanup.process_table import ProcessTable
from tests._process_table_venue import answering_peer

_QUICKLY = 0.05


def _raising_read() -> ProcessTable:
    msg = "boom"
    raise RuntimeError(msg)


def test_a_peer_answering_the_current_request_is_read_with_everything_it_reported() -> None:
    table = ProcessTable(frozenset({Path("/ws/held")}), "/proc", gaps=("pid 1 hidden",), eviction_gaps=("pid 7 muted",))

    with answering_peer("peer-a", table):
        reading = read_fresh(("peer-a",), wait_seconds=10)

    assert reading.refusals == ()
    (answered,) = reading.tables
    assert (answered.pod, answered.usable, answered.paths) == ("peer-a", True, ("/ws/held",))
    assert (answered.gaps, answered.eviction_gaps) == (("pid 1 hidden",), ("pid 7 muted",))


def test_a_volume_the_request_cannot_be_written_to_refuses_instead_of_raising() -> None:
    directory = peer_tables.tables_directory()
    directory.write_text("a file where the directory belongs", encoding="utf-8")

    reading = read_fresh(("peer-a",), wait_seconds=_QUICKLY)

    assert reading.tables == ()
    assert [refusal.split(" (")[0] for refusal in reading.refusals] == [
        f"no request for peer tables could be written under {directory}"
    ]


def test_a_roster_with_no_peer_asks_nobody_and_writes_nothing_to_the_volume() -> None:
    reading = read_fresh((), wait_seconds=_QUICKLY)

    assert reading == PeerReading()
    assert not peer_tables.tables_directory().exists()


def test_a_pod_that_published_nothing_is_named() -> None:
    reading = read_fresh(("peer-a",), wait_seconds=_QUICKLY)

    assert reading.tables == ()
    assert [refusal.split(":")[0] for refusal in reading.refusals] == ["pod peer-a has published no table"]


def test_a_table_that_answers_an_older_request_is_stale_and_named() -> None:
    publish(PodTable("peer-a", 1, usable=True, paths=("/ws/held",)))

    reading = read_fresh(("peer-a",), wait_seconds=_QUICKLY)

    assert reading.tables == ()
    (refusal,) = reading.refusals
    assert refusal.startswith("pod peer-a answered request 1, not ")
    assert refusal.endswith(": its publisher has stopped or is behind")


def test_a_table_that_cannot_be_read_is_named_with_its_cause() -> None:
    peer_tables.tables_directory().mkdir(parents=True, exist_ok=True)
    (peer_tables.tables_directory() / "peer-a.json").write_text("{not json", encoding="utf-8")

    reading = read_fresh(("peer-a",), wait_seconds=_QUICKLY)

    assert len(reading.refusals) == 1
    assert reading.refusals[0].startswith("pod peer-a published a table that cannot be read (JSONDecodeError")


@pytest.mark.parametrize(
    "invalid",
    [
        {"pod": "different-pod"},
        {"usable": "false"},
        {"paths": "/ws/held"},
        {"generation": str(10**30)},
    ],
)
def test_a_malformed_fresh_answer_cannot_authorize_reclaim(invalid: dict[str, object]) -> None:
    directory = peer_tables.tables_directory()
    directory.mkdir(parents=True, exist_ok=True)
    answer = {
        "pod": "peer-a",
        "generation": 10**30,
        "usable": True,
        "paths": ["/ws/held"],
        "gaps": [],
        "eviction_gaps": [],
        **invalid,
    }
    (directory / "peer-a.json").write_text(json.dumps(answer), encoding="utf-8")

    reading = read_fresh(("peer-a",), wait_seconds=_QUICKLY)

    assert reading.tables == ()
    assert reading.refusals[0].startswith("pod peer-a published a table that cannot be read")


def test_a_peer_that_could_not_read_its_own_table_refuses_with_its_reason() -> None:
    with answering_peer("peer-a", ProcessTable(frozenset(), "", ("no pid answered",))):
        reading = read_fresh(("peer-a",), wait_seconds=10)

    assert reading.refusals == ("pod peer-a could not read its process table (no pid answered)",)


def test_a_publisher_that_fails_answers_with_the_failure_instead_of_going_silent() -> None:
    with answering_peer("peer-a", _raising_read):
        reading = read_fresh(("peer-a",), wait_seconds=10)

    assert reading.refusals == (
        "pod peer-a could not read its process table (the publisher failed (RuntimeError: boom))",
    )


def test_every_request_is_numbered_above_the_one_before_even_when_the_request_file_is_lost() -> None:
    first = request_generation()
    (peer_tables.tables_directory() / "request").unlink()

    second = request_generation()
    third = request_generation()

    assert first < second < third


def test_one_request_is_answered_once_however_long_the_publisher_polls() -> None:
    reads: list[int] = []

    def counting() -> ProcessTable:
        reads.append(1)
        return ProcessTable(frozenset(), "/proc")

    with answering_peer("peer-a", counting):
        read_fresh(("peer-a",), wait_seconds=10)
        time.sleep(0.2)
        first_request_reads = len(reads)
        read_fresh(("peer-a",), wait_seconds=10)

    assert (first_request_reads, len(reads)) == (1, 2)


def test_tables_of_pods_off_the_roster_are_removed_after_an_hour_and_every_other_table_stays() -> None:
    old = time.time() - ABANDONED_AFTER_SECONDS - 60
    for pod, modified in (("gone-old", old), ("gone-young", time.time()), ("peer-a", old)):
        publish(PodTable(pod, 1, usable=True))
        path = peer_tables.tables_directory() / f"{pod}.json"
        os.utime(path, (modified, modified))

    read_fresh(("peer-a",), wait_seconds=_QUICKLY)

    assert sorted(path.name for path in peer_tables.tables_directory().glob("*.json")) == [
        "gone-young.json",
        "peer-a.json",
    ]
