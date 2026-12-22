"""The environment and directory the running code stands in, in a process whose threads serve different runs.

``os.environ`` and the working directory belong to the whole process. What belongs to one run, or to one block of work,
is held in a context variable here: read it with :func:`environ`, :func:`getenv` and :func:`scope_directory`.
:mod:`teatree.utils.run` hands both to every child it starts, and :func:`carrying_scope` takes them into a new thread.
"""

import os
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

#: The task a process runs for: set on every process started for one task's run, and read to act as that run.
RUN_TASK_ENV = "FACTORY_TASK_ID"


@dataclass(frozen=True, slots=True)
class _Scope:
    variables: Mapping[str, str]
    directory: Path | None


_scope: ContextVar[_Scope | None] = ContextVar("teatree_environment_scope", default=None)


def environ() -> Mapping[str, str]:
    """The scope's complete environment, else the process's own ``os.environ``."""
    scope = _scope.get()
    return os.environ if scope is None else scope.variables


def getenv(name: str, default: str = "") -> str:
    return environ().get(name, default)


def scope_directory() -> Path | None:
    """The directory the scope stands in; ``None`` leaves the process's working directory."""
    scope = _scope.get()
    return None if scope is None else scope.directory


@contextmanager
def scoped_environ(
    overrides: Mapping[str, str] | None = None,
    *,
    remove: Iterable[str] = (),
    base: Mapping[str, str] | None = None,
    directory: Path | None = None,
) -> Generator[None]:
    """For the block, in this context alone: *base* (else the current environment) without *remove*, plus *overrides*.

    ``os.environ`` is never written, so no other thread sees any of it.
    """
    dropped = frozenset(remove)
    variables = {name: value for name, value in (environ() if base is None else base).items() if name not in dropped}
    variables.update(overrides or {})
    token = _scope.set(_Scope(MappingProxyType(variables), directory or scope_directory()))
    try:
        yield
    finally:
        _scope.reset(token)


def carrying_scope[**P, R](target: Callable[P, R]) -> Callable[P, R]:
    """*target*, run under the caller's scope in whatever thread calls it: a new thread starts with none."""
    scope = _scope.get()

    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _scope.set(scope)
        try:
            return target(*args, **kwargs)
        finally:
            _scope.reset(token)

    return run


def child_environment(explicit: dict[str, str] | None) -> dict[str, str] | None:
    """What a child is started with: the caller's *explicit* environment, else the scope's, else the process's."""
    if explicit is not None or _scope.get() is None:
        return explicit
    return dict(environ())


def own_settings_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """*source* (else the scope's environment) for a child that picks its own Django settings module.

    A checkout's ``manage.py`` and a child ``t3`` set theirs with ``setdefault``; an inherited one wins over it.
    """
    return {
        name: value
        for name, value in (environ() if source is None else source).items()
        if name != "DJANGO_SETTINGS_MODULE"
    }


def child_directory(explicit: str | Path | None) -> str | Path | None:
    """Where a child starts: *explicit*, taken from the scope's directory when relative, else that directory."""
    directory = scope_directory()
    if directory is None:
        return explicit
    return directory if explicit is None else directory / explicit


@contextmanager
def patched_environ(overrides: Mapping[str, str], *, remove: tuple[str, ...] = ()) -> Generator[None]:
    """Apply *overrides* to the whole PROCESS's ``os.environ`` for the block, then restore.

    Every thread sees it, so in a process that serves runs its one caller only takes variables away: the dispatch
    spawn window, for a child started by a library that reads ``os.environ`` itself. Anything else uses
    :func:`scoped_environ`.
    """
    touched = set(overrides) | set(remove)
    saved = {key: os.environ.get(key) for key in touched}
    try:
        os.environ.update(overrides)
        for key in remove:
            os.environ.pop(key, None)
        yield
    finally:
        for key, previous in saved.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
