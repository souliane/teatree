"""Git a write transaction asks for, read with no transaction open and answered inside one.

Inside :func:`replay_round` a git fact or command the active answers have not read raises
:class:`GitFactMissingError` after keeping its reader. The caller rolls the transaction back, reads what
is missing with no lock held, and tries again, so git never runs while the transaction holds its locks.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from subprocess import SubprocessError
from typing import cast

from teatree.utils.git_containment.argv import said
from teatree.utils.thread_db import in_write_window

type Signature = tuple[str, tuple[str, ...], str]
#: A named fact (``head:<path>``), or a git command as its runner, argv and keyword arguments.
type Ask = str | Signature


class GitFactMissingError(Exception):
    def __init__(self, ask: Ask) -> None:
        super().__init__(f"git {ask if isinstance(ask, str) else ' '.join(ask[1])!r} is not read yet")
        self.ask = ask


class GitAnswers(ABC):
    @abstractmethod
    def begin_round(self) -> None: ...

    @abstractmethod
    def answer[T](self, ask: Ask, read: Callable[[], T]) -> T: ...

    @property
    @abstractmethod
    def missed(self) -> bool:
        """Whether this round asked for git not read yet, even when the asker swallowed the error."""


@dataclass
class GitReplay(GitAnswers):
    """Answers for one transaction: the n-th ask gets what was read for it, if it was the n-th ask before."""

    outcomes: list[tuple[Ask, object]] = field(default_factory=list)
    pending: tuple[Ask, Callable[[], object]] | None = None
    position: int = 0

    def begin_round(self) -> None:
        self.position, self.pending = 0, None

    def answer[T](self, ask: Ask, read: Callable[[], T]) -> T:
        index, self.position = self.position, self.position + 1
        if index < len(self.outcomes) and self.outcomes[index][0] == ask:
            outcome = self.outcomes[index][1]
            if isinstance(outcome, Exception):
                raise outcome
            return cast("T", outcome)
        del self.outcomes[index:]
        if self.pending is None:
            self.pending = (ask, read)
        raise GitFactMissingError(ask)

    @property
    def missed(self) -> bool:
        return self.pending is not None

    def read_pending(self) -> None:
        if self.pending is None:
            return
        ask, read = self.pending
        self.pending = None
        try:
            outcome = read()
        except (RuntimeError, OSError, SubprocessError) as exc:
            outcome = exc
        self.outcomes.append((ask, outcome))


_ACTIVE: ContextVar[GitAnswers | None] = ContextVar("git_answers", default=None)
_AHEAD: ContextVar[dict[Ask, object] | None] = ContextVar("git_read_ahead", default=None)
_WARMING: ContextVar[set[Ask] | None] = ContextVar("git_read_ahead_warming", default=None)
_READ_FAILURES = (RuntimeError, OSError, SubprocessError)


@contextmanager
def replay_round(answers: GitAnswers) -> Generator[None]:
    answers.begin_round()
    token = _ACTIVE.set(answers)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


@contextmanager
def rolled_back_unless_answered(answers: GitAnswers) -> Generator[None]:
    """A round inside the caller's transaction, rolled back when it asked for git not read yet."""
    from django.db import transaction

    with replay_round(answers):
        yield
    if answers.missed:
        transaction.set_rollback(True)


@contextmanager
def fresh_git_reads() -> Generator[None]:
    """A post-commit operation can change the checkouts an enclosing transition has already read."""
    token = _AHEAD.set(None)
    try:
        yield
    finally:
        _AHEAD.reset(token)


def matches_read_ahead(ask: Ask, value: object) -> bool:
    """Compare a read's inputs without requesting a Git command from the replay sweep."""
    ahead = _AHEAD.get()
    if ahead is None:
        return True
    if _WARMING.get() is not None:
        ahead.setdefault(ask, value)
    return ahead.get(ask, value) == value


@contextmanager
def read_ahead(warm: Callable[[], object], *, refresh: bool = False) -> Generator[None]:
    """Run *warm* now, before a write window opens, and answer the git it read from memory until the block ends.

    Nested blocks add their answers to the outer one. Outside a write window a refresh repeats inherited Git reads once,
    keeping the original inputs for drift checks and answers for other tickets in a replay batch.
    """
    outer = _AHEAD.get()
    token = _AHEAD.set({} if outer is None else outer)
    try:
        warming = _WARMING.set(set(outer) if refresh and outer and not in_write_window() else set())
        try:
            warm()
        finally:
            _WARMING.reset(warming)
        yield
    finally:
        _AHEAD.reset(token)


def _answer[T](outcome: object) -> T:
    if isinstance(outcome, _READ_FAILURES):
        raise outcome
    return cast("T", outcome)


def asked[T](ask: Ask, read: Callable[[], T]) -> T:
    """What *read* returns: read ahead, read now with no round active, else answered by the round's answers."""
    ahead, active = _AHEAD.get(), _ACTIVE.get()
    refresh = _WARMING.get()
    if ahead is not None and ask in ahead and (refresh is None or ask not in refresh):
        return _answer(ahead[ask])
    if ahead is not None and active is None and refresh is not None:
        refresh.discard(ask)
        try:
            ahead[ask] = read()
        except _READ_FAILURES as exc:
            ahead[ask] = exc
        return _answer(ahead[ask])
    return read() if active is None else active.answer(ask, read)


def batch_read_ahead(name: str, paths: tuple[str, ...]) -> bool:
    return (name, paths, "") in (_AHEAD.get() or {})


def read_git_batch[T](name: str, paths: tuple[str, ...], read: Callable[[], T]) -> T:
    return asked((name, paths, ""), read) if paths else read()


def replayed_git[**P, R](run: Callable[P, R]) -> Callable[P, R]:
    @wraps(run)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        cmd = args[0] if args else kwargs.get("cmd")
        if not isinstance(cmd, Sequence) or not cmd or cmd[0] != "git":
            return run(*args, **kwargs)
        signature = (
            call.__name__,
            tuple(cmd),
            said(cmd),
            repr(sorted((key, value) for key, value in kwargs.items() if key != "env")),
        )
        return asked(signature, lambda: run(*args, **kwargs))

    return call
