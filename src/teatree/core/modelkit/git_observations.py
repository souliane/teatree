"""The git facts a sweep keeps on its tickets, answered by name in its replay rounds (``teatree.utils.git_replay``)."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import cast

from teatree.core.modelkit.task_failure_taxonomy import GIT_READS_UNSETTLED_PREFIX
from teatree.utils import git
from teatree.utils.git_replay import Ask, GitAnswers, GitFactMissingError, asked
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

#: The ``Ticket.extra`` key a sweep keeps its facts under: ``{key: [value, read at]}``.
GIT_OBSERVATIONS_KEY = "git_observations"
#: Key prefix of a checkout's HEAD, the fact that changes under a held ticket and is read again in turn.
HEAD_OBSERVATION = "head:"
#: Key prefix of whether a checkout has a commit; '' (not found) can change once the commit is fetched.
COMMIT_OBSERVATION = "has:"
#: Key prefix of the head a checkout had at a past instant, from its reflog: it never changes.
REFLOG_OBSERVATION = "reflog:"


class WorktreeProbeUnverifiableError(RuntimeError):
    """A present checkout could not answer a probe required to advance its ticket."""

    @property
    def settlement_reason(self) -> str:
        return f"{GIT_READS_UNSETTLED_PREFIX}{self}"


_STRICT: ContextVar[bool] = ContextVar("strict_checkout_reads", default=False)


@contextmanager
def checkout_reads(*, strict: bool) -> Generator[None]:
    """A strict block, for a transition that holds and retries, refuses a present checkout git cannot read."""
    token = _STRICT.set(strict or _STRICT.get())
    try:
        yield
    finally:
        _STRICT.reset(token)


@contextmanager
def lenient_checkout_reads() -> Generator[None]:
    """A read that only warms the cache or keys a task skips an unread checkout, even inside a strict block."""
    token = _STRICT.set(False)
    try:
        yield
    finally:
        _STRICT.reset(token)


def skip_unread_checkout(reason: str) -> None:
    """Skip a present checkout git cannot read, or refuse it inside a strict block so its transition holds."""
    if _STRICT.get():
        raise WorktreeProbeUnverifiableError(reason)


def changes_while_held(key: str, value: str) -> bool:
    """Whether a kept fact can change under a held ticket, so a later pass reads it again in turn."""
    return key.startswith(HEAD_OBSERVATION) or (key.startswith(COMMIT_OBSERVATION) and not value)


@dataclass(frozen=True, slots=True)
class _SweepAnswer:
    value: object


@dataclass
class GitObservations(GitAnswers):
    """What one sweep knows about git: the facts, when each was read, and the ones still to read."""

    values: dict[str, str] = field(default_factory=dict)
    read_at: dict[str, str] = field(default_factory=dict)
    missing: dict[str, Callable[[], object]] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)
    runs_commands: bool = False
    asked_a_command: bool = False
    _transient: dict[str, _SweepAnswer] = field(default_factory=dict)
    _expired: dict[str, str] = field(default_factory=dict)

    def begin_round(self) -> None:
        self.used.clear()
        self.asked_a_command = False

    def answer[T](self, ask: Ask, read: Callable[[], T]) -> T:
        if not isinstance(ask, str):
            # A command's outcome is no fact a ticket can keep: the sweep reads it ahead and runs what it did not.
            if self.runs_commands:
                return read()
            self.asked_a_command = True
            raise GitFactMissingError(ask)
        if ask in self._transient:
            return cast("T", self._transient[ask].value)
        self.used.add(ask)
        if ask not in self.values:
            self.missing[ask] = read
            raise GitFactMissingError(ask)
        return cast("T", self.values[ask])

    @property
    def missed(self) -> bool:
        return self.asked_a_command or bool(self.missing.keys() & self.used)

    def expire(self, key: str) -> None:
        """Queue *key* to be read again; its last value comes back through :meth:`read_missing` when no time is left."""
        if key in self.values:
            self._expired[key] = self.values.pop(key)
            self.missing[key] = _reader_of(key)

    def expire_oldest_changing(self, count: int) -> None:
        """Queue the *count* oldest kept facts that can change under a held ticket, so they are read in one round."""
        changing = [key for key, value in self.values.items() if changes_while_held(key, value)]
        for key in sorted(changing, key=self.read_at.__getitem__)[:count]:
            self.expire(key)

    def read_missing(self, *, now: str, out_of_time: Callable[[], bool]) -> None:
        """Run the kept readers, at least one; an expired fact not reached keeps its last value and date."""
        for index, (key, read) in enumerate(list(self.missing.items())):
            if index and out_of_time():
                if key in self._expired:
                    self.values[key] = self._expired[key]
                    del self.missing[key]
                continue
            value = read()
            if isinstance(value, str):
                self.values[key] = value
                self.read_at[key] = now
            else:
                self._transient[key] = _SweepAnswer(value)
            del self.missing[key]


def _head_reader(path: str) -> Callable[[], str]:
    def read() -> str:
        try:
            return git.head_sha(repo=path)
        except (CommandFailedError, OSError):
            return ""

    return read


def _commit_reader(path: str, sha: str) -> Callable[[], str]:
    def read() -> str:
        probe = ["git", "cat-file", "-e", f"{sha}^{{commit}}"]
        return "yes" if run_allowed_to_fail(probe, cwd=path, expected_codes=None).returncode == 0 else ""

    return read


def _reflog_reader(path: str, instant: str) -> Callable[[], str]:
    def read() -> str:
        return git.run(repo=path, args=["rev-parse", "--verify", "--quiet", f"HEAD@{{{instant}}}"])

    return read


def _reader_of(key: str) -> Callable[[], str]:
    """The reader of a kept fact, rebuilt from its key."""
    if key.startswith(HEAD_OBSERVATION):
        return _head_reader(key.removeprefix(HEAD_OBSERVATION))
    if key.startswith(REFLOG_OBSERVATION):
        path, instant = key.removeprefix(REFLOG_OBSERVATION).removesuffix("}").rsplit("@{", 1)
        return _reflog_reader(path, instant)
    path, sha = key.removeprefix(COMMIT_OBSERVATION).rsplit(":", 1)
    return _commit_reader(path, sha)


def head_at(path: str) -> str:
    """The HEAD of the checkout at *path*, '' when it cannot be read: the one head read a sweep replays."""
    return asked(f"{HEAD_OBSERVATION}{path}", _head_reader(path))


def head_when(path: str, instant: str) -> str:
    """The head the checkout at *path* had at *instant*, '' when its reflog does not reach back that far."""
    return asked(f"{REFLOG_OBSERVATION}{path}@{{{instant}}}", _reflog_reader(path, instant))


def has_commit_at(path: str, sha: str) -> bool:
    """Whether the checkout at *path* has commit *sha*: the one commit probe a sweep replays."""
    return bool(asked(f"{COMMIT_OBSERVATION}{path}:{sha}", _commit_reader(path, sha)))
