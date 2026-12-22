import logging
import threading
from collections import deque
from typing import Protocol

logger = logging.getLogger(__name__)


class Queued(Protocol):
    def run(self) -> None: ...

    def drop(self) -> None: ...


class ComparisonQueue:
    """One worker asks the model in turn; a full backlog drops its oldest comparison, recorded as skipped."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._waiting: deque[Queued] = deque()
        self._serving = False
        self._changed = threading.Condition()

    def put(self, comparison: Queued) -> None:
        with self._changed:
            dropped = self._waiting.popleft() if len(self._waiting) >= self.size else None
            self._waiting.append(comparison)
            start, self._serving = not self._serving, True
        if dropped is not None:
            logger.warning("the decision model comparison backlog is full; its oldest comparison is dropped")
            dropped.drop()
        if start:
            self._start()

    def wait(self) -> None:
        with self._changed:
            self._changed.wait_for(lambda: not self._serving)

    def _start(self) -> None:
        try:
            threading.Thread(target=self._serve, name="decision-model-comparison", daemon=True).start()
        except RuntimeError:
            logger.warning("no thread for the decision model comparisons; the waiting ones are skipped")
            for comparison in self._take_all():
                comparison.drop()

    def _serve(self) -> None:
        while (comparison := self._next()) is not None:
            try:
                comparison.run()
            except Exception:
                logger.exception("a decision model comparison could not be recorded")

    def _next(self) -> Queued | None:
        with self._changed:
            if self._waiting:
                return self._waiting.popleft()
            self._serving = False
            self._changed.notify_all()
            return None

    def _take_all(self) -> list[Queued]:
        with self._changed:
            taken = list(self._waiting)
            self._waiting.clear()
            self._serving = False
            self._changed.notify_all()
        return taken


__all__ = ["ComparisonQueue", "Queued"]
