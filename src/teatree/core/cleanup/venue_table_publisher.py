"""Publishes this pod's process table to the shared checkout volume whenever a reader asks for a fresh one.

Run as ``python -P -m teatree.core.cleanup.venue_table_publisher`` by every pod that mounts the checkouts but does not
reclaim them. It needs no Django settings and no control database, and an error is published as the pod's own gap
rather than ending the loop, so the reader names the pod instead of waiting on a process that is gone.
"""

import sys
import threading
from collections.abc import Callable

from teatree.core.cleanup import peer_tables
from teatree.core.cleanup.peer_tables import PodTable
from teatree.core.cleanup.process_table import ProcessTable


def table_of(pod: str, generation: int, read: Callable[[], ProcessTable]) -> PodTable:
    try:
        table = read()
    except Exception as exc:  # noqa: BLE001 — a reader waits for this answer, so the failure is the answer
        return PodTable(pod, generation, usable=False, gaps=(f"the publisher failed ({type(exc).__name__}: {exc})",))
    return PodTable(
        pod,
        generation,
        usable=table.usable,
        paths=tuple(sorted(map(str, table.paths))),
        gaps=table.gaps,
        eviction_gaps=table.eviction_gaps,
    )


def serve(
    pod: str,
    read: Callable[[], ProcessTable],
    *,
    stop: threading.Event,
    poll_seconds: float = peer_tables.POLL_SECONDS,
) -> None:
    answered = 0
    while not stop.is_set():
        if (requested := peer_tables.requested_generation()) > answered:
            try:
                peer_tables.publish(table_of(pod, requested, read))
            except OSError as exc:
                sys.stderr.write(f"venue table publisher: could not publish for request {requested}: {exc}\n")
            answered = requested
        stop.wait(poll_seconds)


def main() -> None:
    serve(peer_tables.own_pod_name(), ProcessTable.of_this_pod, stop=threading.Event())


if __name__ == "__main__":
    main()
