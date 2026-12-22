"""Where the running code STANDS: its run's checkout, else where the operator stood when they invoked ``t3``.

A run served inside a long-lived process has no working directory of its own — the process has one, shared by every
thread — so its checkout travels in the :mod:`teatree.utils.env` scope, and every reader here answers with it first.
:mod:`teatree.core.live_runs` tells the guards who is working in which checkout.

The host launcher runs the CLI inside a container via ``docker compose exec``, which
starts the process in the image's own WORKDIR (``/home/teatree``). The host cwd is never
propagated, so inside the container ``Path.cwd()`` is the same directory no matter where
the operator stands. For most commands that is harmless — they take their bearings from
config, the DB, or an explicit argument. It is fatal for a command whose entire contract
IS "resolve from where I am": ``t3 push`` names the repository from cwd.

**Why an environment variable and not ``docker compose exec --workdir``.** A
``--workdir`` must name a path that exists INSIDE the container, and the host cwd
usually has no container counterpart — only the bind-mounted working tree is
reachable there. Passing the host cwd unconditionally makes docker fail the exec
outright ("no such file or directory") for every invocation from ``~``, ``/tmp``,
or any repo outside the mount, i.e. it breaks every other containerized command to
serve this one. Passing it only when it happens to be mappable is worse: the CLI
would then run under two different cwds depending on where the operator stood,
silently changing behaviour for every cwd-sensitive code path at once (config
discovery, git-repo detection, relative path arguments) with no test covering the
split.

So the cwd crosses the boundary as DATA that a caller opts into reading. the host
launcher translates the host cwd into container coordinates — it is the only layer that
knows the mount mapping — and exports it here. Unset (the operator stands outside the
mounted tree, or no working tree is mounted at all) the value degrades to
``Path.cwd()``.

The general rule this encodes: **a path read on one side of the container boundary is
meaningless on the other unless something explicitly translates it.** The DB
``overlays`` registry is the other case: its stored ``~``-rooted path resolves under the
operator's home on the host and under ``/home/teatree`` in the container
(``config.discovery._registry_project_path``).
"""

import logging
import os
from pathlib import Path

from teatree.utils.env import scope_directory

#: Set by the host launcher to the CONTAINER-side path of the operator's host cwd.
#: Never a host path — translating is the wrapper's job, not the reader's.
INVOCATION_CWD_ENV = "FACTORY_INVOCATION_CWD"
INVOCATION_CWD_UNSET_PROBLEM = f"{INVOCATION_CWD_ENV} is unset (not declared)"
ORIG_CWD_ENV = "T3_ORIG_CWD"

_log = logging.getLogger(__name__)


def standing_directory() -> Path:
    """The directory the running code stands in: its run's checkout, else the process's working directory."""
    return scope_directory() or Path.cwd()


def from_here(path: str) -> str:
    """A run's relative *path* argument, taken from its checkout; outside a run, and for an absolute one, unchanged."""
    directory = scope_directory()
    return path if directory is None or not path or Path(path).is_absolute() else str(directory / path)


def _read_declaration() -> tuple[str, Path | None]:
    value = os.environ.get(INVOCATION_CWD_ENV, "").strip()
    if not value:
        return value, None
    candidate = Path(value)
    try:
        return value, candidate if candidate.is_dir() else None
    except OSError:
        return value, None


def _declaration_problem(declared: str, candidate: Path | None) -> str | None:
    if not declared:
        return INVOCATION_CWD_UNSET_PROBLEM
    if candidate is not None:
        return None
    return f"{INVOCATION_CWD_ENV}={declared!r} is declared but does not resolve here"


def declared_invocation_cwd_with_problem() -> tuple[Path | None, str | None]:
    if (checkout := scope_directory()) is not None:
        return checkout, None
    declared, candidate = _read_declaration()
    if declared and candidate is None:
        _log.warning(
            "%s=%r is not a directory in this runtime — ignoring it and falling back to the process cwd. "
            "It must name the CONTAINER-side path of your checkout, not the host path.",
            INVOCATION_CWD_ENV,
            declared,
        )
    return candidate, _declaration_problem(declared, candidate)


def declared_invocation_cwd() -> Path | None:
    """The declared container-side cwd, or ``None`` when nothing usable was declared.

    Split out from :func:`invocation_cwd` because the two callers need different
    fallbacks. ``invocation_cwd`` wants ``Path.cwd()``; a caller with its own
    richer chain (``resolve.intake``'s ``T3_ORIG_CWD`` → ``PWD`` → ``Path.cwd()``)
    must be able to tell "nothing was declared" from "the declaration IS the
    process cwd", and can only do that if the absence is representable.

    A declared path that does not resolve to a directory here is ignored rather than
    trusted — a stale or untranslated value must not silently redirect a command to a
    path that means something different on this side. Discarding it is logged, because
    the fallback is the process cwd, which can be the wrong directory, and the refusals
    that tell operators to export this variable are unreadable if a bad value discards
    without a word.
    """
    candidate, _ = declared_invocation_cwd_with_problem()
    return candidate


def invocation_cwd_declaration_problem() -> str | None:
    if scope_directory() is not None:
        return None
    declared, candidate = _read_declaration()
    return _declaration_problem(declared, candidate)


def invocation_cwd() -> Path:
    """The directory the operator invoked ``t3`` from, in THIS runtime's coordinates.

    Falls back to :func:`Path.cwd` when nothing declared one, so a host-native run
    and a containerized run from outside the mounted tree both behave as before.
    """
    return declared_invocation_cwd() or Path.cwd()


def caller_cwd() -> Path:
    """The declared cwd, else the shell directory a ``t3`` launcher recorded before changing into the project."""
    if (declared := declared_invocation_cwd()) is not None:
        return declared
    return Path(os.environ.get(ORIG_CWD_ENV) or os.environ.get("PWD") or Path.cwd())


def operator_cwd() -> Path:
    """The process cwd when it sits inside a checkout, else :func:`invocation_cwd`.

    An agent spawned from a host launcher session inherits that session's declaration
    with the rest of its env, so the checkout the agent actually ``cd``'d into must win.
    """
    cwd = standing_directory()
    if any((directory / ".git").exists() for directory in (cwd, *cwd.parents)):
        return cwd
    return invocation_cwd()


__all__ = [
    "INVOCATION_CWD_ENV",
    "INVOCATION_CWD_UNSET_PROBLEM",
    "ORIG_CWD_ENV",
    "caller_cwd",
    "declared_invocation_cwd",
    "declared_invocation_cwd_with_problem",
    "from_here",
    "invocation_cwd",
    "invocation_cwd_declaration_problem",
    "operator_cwd",
    "standing_directory",
]
