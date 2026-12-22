"""The last bytes a child wrote to a pipe, read as it writes, so a flood costs the reader a fixed amount of memory."""

import os
import select
import threading

POLL_SECONDS = 0.1
DRAIN_SECONDS = 2.0
CHUNK_BYTES = 64 * 1024


class OutputTail:
    def __init__(self, descriptor: int, limit: int) -> None:
        self._descriptor = descriptor
        self._limit = limit
        self._kept = bytearray()
        self._finished = threading.Event()
        self._thread = threading.Thread(target=self._pump, name="factory-agent-output-tail", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        while not self._finished.is_set():
            if not select.select([self._descriptor], [], [], POLL_SECONDS)[0]:
                continue
            chunk = os.read(self._descriptor, CHUNK_BYTES)
            if not chunk:
                return
            self._kept += chunk
            del self._kept[: -self._limit]

    def finish(self) -> str:
        self._thread.join(DRAIN_SECONDS)
        self._finished.set()
        self._thread.join()
        os.close(self._descriptor)
        return self._kept.decode(errors="replace")
