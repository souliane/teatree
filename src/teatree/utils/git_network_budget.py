import logging
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

logger = logging.getLogger(__name__)

SPENT_MARKER = "git network budget of"


def spent_message(limit: int) -> str:
    return f"tick's {SPENT_MARKER} {limit} calls is spent"


DEFAULT_GIT_NETWORK_CALLS = 24
#: Caps the git network calls of one tick; unset or invalid keeps the default.
GIT_NETWORK_CALLS_SETTING = "FACTORY_TICK_GIT_NETWORK_CALLS"
_NETWORK_READ_VERBS = frozenset({"fetch", "ls-remote", "pull", "clone", "fetch-pack"})


class GitNetworkBudget:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._limit: int | None = None
        self._calls = 0
        self._allowance = 0
        self._refusals = 0
        self._warned = False

    @contextmanager
    def granted(self, calls: int) -> Iterator[None]:
        """Allow *calls* reads beyond the limit inside the block; what it did not spend is withdrawn when it ends."""
        extra = max(calls, 0)
        with self._lock:
            self._allowance += extra
        try:
            yield
        finally:
            with self._lock:
                self._allowance -= min(extra, self._allowance)

    @property
    def refusals(self) -> int:
        """How many network reads the budget has refused so far; a caller compares it around a fail-open probe."""
        return self._refusals

    def claim(self, verb: str, args: Sequence[str]) -> int | None:
        if os.environ.get("T3_LOOPS_TICK_SUBPROCESS") != "1":
            return None
        if not self._is_network_read(verb, args):
            return None
        with self._lock:
            if self._limit is None:
                self._limit = self._configured_limit()
            if self._calls < self._limit:
                self._calls += 1
                return None
            if self._allowance > 0:
                self._allowance -= 1
                self._calls += 1
                return None
            self._refusals += 1
            if not self._warned:
                self._warned = True
                logger.warning(spent_message(self._limit))
            return self._limit

    @staticmethod
    def _configured_limit() -> int:
        try:
            limit = int(os.environ.get(GIT_NETWORK_CALLS_SETTING, str(DEFAULT_GIT_NETWORK_CALLS)))
        except ValueError:
            return DEFAULT_GIT_NETWORK_CALLS
        return limit if limit >= 0 else DEFAULT_GIT_NETWORK_CALLS

    @staticmethod
    def _is_network_read(verb: str, args: Sequence[str]) -> bool:
        if verb in _NETWORK_READ_VERBS:
            return True
        if verb in {"remote", "submodule"}:
            return next((arg for arg in args if not arg.startswith("-")), None) == "update"
        return False


git_network_budget = GitNetworkBudget()
