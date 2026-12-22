"""Typed subprocess wrappers.

Every ``subprocess.run`` / ``subprocess.Popen`` call in ``src/teatree`` MUST go
through these wrappers.  Raw subprocess usage is the ``subprocess-egress``
chokepoint in ``src/teatree/quality/chokepoints.yaml``, enforced by the
``check-chokepoints`` prek hook (see ``scripts/hooks/check_chokepoints.py``).
Every ``git`` argv leaves through :mod:`teatree.utils.git_containment.control_plane`: pinned always, and contained
where runs write the checkouts, so nothing a checkout's configuration names runs in the control plane.

A child starts with the environment and in the directory of the caller's :mod:`teatree.utils.env` scope, when one
is open and the caller names neither.

Three entry points:

- ``run_checked`` — raises ``CommandFailedError`` on non-zero.  Use for
    infrastructure calls where failure is a bug: ``createdb``, ``dropdb``,
    ``docker compose``, ``pg_restore``, ``git worktree``.
- ``run_allowed_to_fail`` — returns the ``CompletedProcess`` when the return
    code is in ``expected_codes``; raises ``CommandFailedError`` otherwise.
    Use for probes and idempotent cleanup where the caller inspects the result.
- ``spawn`` — start a background process.  The caller owns the process
    lifetime (``.terminate()`` / ``.wait()``).
"""

import os
import re
import signal
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from subprocess import DEVNULL, PIPE, STDOUT, CompletedProcess, Popen, SubprocessError, TimeoutExpired
from typing import IO, Self, TypedDict, Unpack, cast

from teatree.deploy_roles import in_control_plane
from teatree.utils.command_redaction import redact_secrets
from teatree.utils.env import child_directory, child_environment
from teatree.utils.git_containment.control_plane import (
    REFUSED_STATUS,
    ControlPlaneRefusalError,
    PreparedGit,
    is_git,
    prepare,
    verb_index,
)
from teatree.utils.git_network_budget import git_network_budget, spent_message
from teatree.utils.git_replay import replayed_git

# The command could not be REACHED, as opposed to having run and failed: absent from
# ``PATH`` (``FileNotFoundError``), not executable (``PermissionError``), or stalled past
# its bound (``TimeoutExpired``). A caller whose read is best-effort catches this to
# degrade; one whose read is load-bearing lets it raise.
SUBPROCESS_UNREACHABLE: tuple[type[BaseException], ...] = (OSError, SubprocessError)

# A long-lived ``check=False`` caller (uvicorn / runserver via service_launch)
# emits stderr for the whole process lifetime; retaining every line leaks memory
# without bound. Only the tail is ever read back — ``CommandFailedError`` shows
# ``_last_lines`` n=20 — so a tail this size keeps the diagnostic while capping
# retention. ``run_streamed`` keeps only the last this-many stderr lines.
STREAMED_STDERR_RETAINED_LINES = 200
# Past a wrapped command's own ``timeout --kill-after=15s`` escalation.
_CHILD_STOP_GRACE_SECONDS = 20
_HTTP_STATUS = re.compile(r"\bHTTP ([1-5]\d\d)\b")
type ProcessStream = int | IO[bytes] | IO[str] | None

__all__ = [
    "DEVNULL",
    "PIPE",
    "STDOUT",
    "STREAMED_STDERR_RETAINED_LINES",
    "SUBPROCESS_UNREACHABLE",
    "BytePipe",
    "CommandFailedError",
    "CompletedProcess",
    "GitNetworkBudgetExhausted",
    "Popen",
    "TimeoutExpired",
    "redact_secrets",
    "run_allowed_to_fail",
    "run_bounded_group",
    "run_checked",
    "run_checked_bytes",
    "run_streamed",
    "spawn",
    "spawn_byte_pipe",
    "spawn_session_leader",
]


class CommandFailedError(RuntimeError):
    """Raised when a subprocess exits with an unexpected return code."""

    def __init__(self, cmd: Sequence[str], returncode: int, stdout: str, stderr: str) -> None:
        self.cmd: list[str] = list(cmd)
        self.returncode = returncode
        self.stdout = stdout or ""
        self.stderr = stderr or ""
        super().__init__(self._format())

    def _format(self) -> str:
        cmd_str = " ".join(redact_secrets(arg) for arg in self.cmd)
        tail = _last_lines(self.stderr or self.stdout, n=20)
        if tail:
            return f"command failed (rc={self.returncode}): {cmd_str}\n{tail}"
        return f"command failed (rc={self.returncode}): {cmd_str}"

    @property
    def http_status(self) -> int | None:
        """The first ``HTTP <status>`` the error output names, for a forge client that keeps the status only there."""
        named = _HTTP_STATUS.search(self.stderr)
        return int(named.group(1)) if named else None


class GitNetworkBudgetExhaustedError(CommandFailedError):
    def __init__(self, cmd: Sequence[str], limit: int) -> None:
        super().__init__(cmd, 128, "", spent_message(limit))


GitNetworkBudgetExhausted = GitNetworkBudgetExhaustedError


def granted_git_network_reads(calls: int) -> AbstractContextManager[None]:
    """Allow this process's tick budget *calls* more git network reads inside the ``with`` block."""
    return git_network_budget.granted(calls)


def git_network_refusals() -> int:
    """How many git network reads this process's tick budget has refused so far."""
    return git_network_budget.refusals


def _last_lines(text: str, *, n: int) -> str:
    lines = (text or "").rstrip().splitlines()
    return "\n".join(lines[-n:])


def _check_budget(cmd: Sequence[str]) -> None:
    if not is_git(cmd) or (index := verb_index(cmd)) is None:
        return
    if (exhausted := git_network_budget.claim(cmd[index], cmd[index + 1 :])) is not None:
        raise GitNetworkBudgetExhausted(cmd, exhausted)


def _unwaited(cmd: Sequence[str]) -> None:
    """A contained git is started only where it is waited on, so its checkout is read again once it exits."""
    if is_git(cmd) and in_control_plane():
        reason = "a contained git starts only through a runner that waits on it and reads its checkout again"
        raise CommandFailedError(cmd, REFUSED_STATUS, "", reason)


def _prepared(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    timeout: float | None = None,
) -> PreparedGit:
    _check_budget(cmd)
    try:
        return prepare(cmd, env=env, cwd=cwd, timeout=timeout)
    except ControlPlaneRefusalError as refusal:
        raise CommandFailedError(cmd, refusal.returncode, refusal.stdout, refusal.stderr) from refusal


@replayed_git
def run_checked(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    stdin_text: str | None = None,
    timeout: float | None = None,
) -> CompletedProcess[str]:
    """Run a command and raise ``CommandFailedError`` on non-zero exit.

    Always captures stdout/stderr as text.  Callers never silently swallow
    failures — if non-zero is expected, use :func:`run_allowed_to_fail`.
    """
    return cast(
        "CompletedProcess[str]", _checked(cmd, decode=True, env=env, cwd=cwd, stdin_text=stdin_text, timeout=timeout)
    )


@replayed_git
def run_checked_bytes(cmd: Sequence[str], *, env: dict[str, str] | None = None) -> CompletedProcess[bytes]:
    """:func:`run_checked` with stdout left as bytes, for output whose exact bytes are the answer."""
    return cast("CompletedProcess[bytes]", _checked(cmd, decode=False, env=env))


class _RunControls(TypedDict, total=False):
    env: dict[str, str] | None
    cwd: str | Path | None
    stdin_text: str | None
    timeout: float | None


def _checked(
    cmd: Sequence[str], *, decode: bool, **controls: Unpack[_RunControls]
) -> CompletedProcess[str] | CompletedProcess[bytes]:
    env, cwd = child_environment(controls.get("env")), child_directory(controls.get("cwd"))
    prepared = _prepared(cmd, env=env, cwd=cwd, timeout=controls.get("timeout"))
    with prepared.settled():
        result = subprocess.run(
            prepared.argv,
            env=prepared.env,
            cwd=str(cwd) if cwd is not None else None,
            input=controls.get("stdin_text"),
            capture_output=True,
            text=decode,
            errors="replace" if decode else None,
            timeout=prepared.timeout,
            check=False,
        )
    if result.returncode != 0:
        stdout, stderr = (_as_text(stream) for stream in (result.stdout, result.stderr))
        raise CommandFailedError(cmd, result.returncode, stdout, stderr)
    return CompletedProcess(list(cmd), result.returncode, result.stdout, result.stderr)


def _as_text(stream: str | bytes) -> str:
    return stream if isinstance(stream, str) else stream.decode(errors="replace")


def _kill_process_group(process: "Popen[str]") -> None:
    """SIGKILL the whole session *process* leads, falling back to the child alone.

    ``os.getpgid`` raises once the child is reaped, and a container without the
    privilege to signal the group raises ``PermissionError``; neither may leave the
    caller with an un-killed child, so both degrade to the direct kill.
    """
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except OSError:
        process.kill()


@replayed_git
def run_bounded_group(
    cmd: Sequence[str],
    *,
    timeout: float,
    expected_codes: Iterable[int] | None = (0,),
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> CompletedProcess[str]:
    """Run *cmd* under a deadline that terminates the whole process GROUP.

    :func:`run_checked`'s ``timeout`` is not a bound for a command that forks.
    ``subprocess.run`` kills only the DIRECT child and then waits on the captured
    pipes, which a surviving grandchild still holds open — so the wait never ends and
    the grandchild is orphaned rather than reaped. ``pass show`` is exactly that shape
    (a bash script that execs ``gpg``).

    ``start_new_session`` makes the child a session leader, so the deadline can
    ``killpg`` every descendant at once. Use this for any command that shells out to a
    daemon-backed helper; :func:`run_checked` remains right for a simple leaf process.

    *expected_codes* matches :func:`run_allowed_to_fail`: ``None`` returns every
    completed exit code, while an unexpected code raises :class:`CommandFailedError`.

    Past the deadline the wait is ``wait()``, never a second ``communicate()``: a
    descendant that ``setsid``-ed out of the killed group still holds the captured pipes,
    so draining to EOF would restore the very unbounded wait this exists to remove.
    ``subprocess.run`` reserves that drain for its ``_mswindows`` branch for the same
    reason.
    """
    env, cwd = child_environment(env), child_directory(None)
    try:
        prepared = _prepared(cmd, env=env, cwd=cwd, timeout=timeout)
    except CommandFailedError as error:
        if expected_codes is None or (
            isinstance(error, GitNetworkBudgetExhausted) and error.returncode in expected_codes
        ):
            return CompletedProcess(list(cmd), error.returncode, error.stdout, error.stderr)
        raise
    with (
        prepared.settled(),
        subprocess.Popen(
            prepared.argv,
            env=prepared.env,
            cwd=cwd,
            stdin=PIPE if stdin_text is not None else DEVNULL,
            stdout=PIPE,
            stderr=PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        ) as process,
    ):
        try:
            stdout, stderr = process.communicate(input=stdin_text, timeout=prepared.timeout)
        except TimeoutExpired:
            _kill_process_group(process)
            process.wait()
            raise
    if expected_codes is not None and process.returncode not in expected_codes:
        raise CommandFailedError(cmd, process.returncode, stdout, stderr)
    return CompletedProcess(list(cmd), process.returncode, stdout, stderr)


@replayed_git
# ast-grep-ignore: ac-django-no-complexity-suppressions
def run_allowed_to_fail(  # noqa: PLR0913 — each keyword-only param is one documented subprocess control (expected_codes/env/cwd/stdin_text/timeout), mirroring run_checked.
    cmd: Sequence[str],
    *,
    expected_codes: Iterable[int] | None = (0,),
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    stdin_text: str | None = None,
    timeout: float | None = None,
) -> CompletedProcess[str]:
    """Run a command and return the result if the exit code is expected.

    *expected_codes* controls what counts as success.  Pass a specific set
    (e.g. ``(0, 1)`` for probes where 1 means "nothing to do") or ``None``
    to accept any exit code.  Unexpected codes raise :class:`CommandFailedError`.

    *stdin_text* mirrors :func:`run_checked`: when given it is fed to the child's
    stdin (piping a dump/SQL/credential in rather than materialising a temp file).
    """
    env, cwd = child_environment(env), child_directory(cwd)
    try:
        prepared = _prepared(cmd, env=env, cwd=cwd, timeout=timeout)
    except CommandFailedError as error:
        if expected_codes is None or (
            isinstance(error, GitNetworkBudgetExhausted) and error.returncode in expected_codes
        ):
            return CompletedProcess(list(cmd), error.returncode, error.stdout, error.stderr)
        raise
    with prepared.settled():
        result = subprocess.run(
            prepared.argv,
            env=prepared.env,
            cwd=str(cwd) if cwd is not None else None,
            input=stdin_text,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=prepared.timeout,
            check=False,
        )
    if expected_codes is not None and result.returncode not in expected_codes:
        raise CommandFailedError(cmd, result.returncode, result.stdout, result.stderr)
    return CompletedProcess(list(cmd), result.returncode, result.stdout, result.stderr)


def _stop_child(process: "Popen[str]") -> None:
    process.terminate()
    try:
        process.wait(timeout=_CHILD_STOP_GRACE_SECONDS)
    except TimeoutExpired:
        process.kill()
        process.wait()


def run_streamed(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    check: bool = True,
    observe_stdout: Callable[[str], None] | None = None,
) -> int:
    """Run a command, inheriting stdin/stdout, teeing stderr live + captured.

    Use for interactive commands where the user needs live output (Django
    management commands, ``uvicorn``, ``tail -f``).  Returns the exit code.
    An observer tees stdout live and receives each line; stderr then stays attached to the caller.
    Checked failures retain the tail of the observed stream. Without an observer,
    stdout stays inherited so live output and interactive prompts work; stderr
    is teed — each chunk is forwarded to the parent's ``stderr`` *and*
    captured — so that when ``check`` is True a non-zero exit raises
    :class:`CommandFailedError` carrying the subcommand's stderr. Without the
    capture, a wrapped failure surfaces as a bare ``command failed (rc=1)``
    with no clue *why* (the ``--thread-ts`` breakage was invisible for
    exactly this reason).

    The captured stderr is bounded to the last
    :data:`STREAMED_STDERR_RETAINED_LINES` lines via a fixed-size deque. A
    long-lived ``check=False`` server (uvicorn / runserver) would otherwise
    accumulate stderr for its whole lifetime; only the tail is ever read back
    (the error shows ``_last_lines`` n=20), so capping retention keeps the
    diagnostic without the unbounded growth.

    An exception leaving the call (a ``KeyboardInterrupt`` raised by a SIGTERM
    handler, a failed write to the parent's stderr) stops the child first, so no
    command outlives the call that started it.
    """
    env, cwd = child_environment(env), child_directory(cwd)
    captured: deque[str] = deque(maxlen=STREAMED_STDERR_RETAINED_LINES)
    try:
        prepared = _prepared(cmd, env=env, cwd=cwd)
    except CommandFailedError as error:
        if check:
            raise
        sys.stderr.write(error.stderr)
        return error.returncode
    with (
        prepared.settled(),
        Popen(
            prepared.argv,
            env=prepared.env,
            cwd=str(cwd) if cwd is not None else None,
            stdout=PIPE if observe_stdout else None,
            stderr=None if observe_stdout else PIPE,
            text=True,
            errors="replace",
        ) as proc,
    ):
        try:
            stream, destination = (proc.stdout, sys.stdout) if observe_stdout else (proc.stderr, sys.stderr)
            for line in cast("IO[str]", stream):
                destination.write(line)
                if observe_stdout:
                    destination.flush()
                    observe_stdout(line)
                captured.append(line)
            destination.flush()
            returncode = proc.wait()
        except BaseException:
            _stop_child(proc)
            raise
    if check and returncode != 0:
        output = "".join(captured)
        raise CommandFailedError(cmd, returncode, output if observe_stdout else "", "" if observe_stdout else output)
    return returncode


def spawn(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    stdout: int | IO[bytes] | IO[str] | None = None,
    stderr: int | IO[bytes] | IO[str] | None = None,
) -> Popen[str]:
    """Spawn a background process.  Caller owns the lifetime.

    Pass ``stdout``/``stderr`` explicitly (``DEVNULL``, ``PIPE``, ``STDOUT``,
    or a file handle) — when both are ``None`` the streams inherit the
    parent's.
    """
    _unwaited(cmd)
    env, cwd = child_environment(env), child_directory(cwd)
    prepared = _prepared(cmd, env=env, cwd=cwd)
    return subprocess.Popen(
        prepared.argv,
        env=prepared.env,
        cwd=str(cwd) if cwd is not None else None,
        stdout=stdout,
        stderr=stderr,
        text=True,
        errors="replace",
    )


@dataclass(frozen=True, slots=True)
class BytePipe:
    """A spawned child whose binary ``stdin``/``stdout`` pipes are both known present.

    The narrowing exists once here so no caller needs a defensive ``is None`` branch for
    two pipes :func:`spawn_byte_pipe` always opens.
    """

    process: Popen[bytes]
    stdin: IO[bytes]
    stdout: IO[bytes]
    settle: Callable[[], None] = lambda: None

    def wait(self) -> int:
        """The child's exit status, once a contained git's checkout has been read again."""
        status = self.process.wait()
        self.settle()
        return status


def spawn_byte_pipe(cmd: Sequence[str]) -> BytePipe:
    """Spawn a background process with BINARY stdin/stdout pipes for the caller to pump.

    Distinct from :func:`spawn`, which is text-mode: a caller relaying an OPAQUE byte
    stream (an HTTP body, a compressed payload) must not have it decoded and re-encoded.
    ``stderr`` is discarded — nothing reads it, and an unread PIPE can fill and block the child.
    """
    env, cwd = child_environment(None), child_directory(None)
    prepared = _prepared(cmd, env=env, cwd=cwd)
    process = subprocess.Popen(prepared.argv, stdin=PIPE, stdout=PIPE, stderr=DEVNULL, env=prepared.env, cwd=cwd)
    return BytePipe(process, cast("IO[bytes]", process.stdin), cast("IO[bytes]", process.stdout), prepared.settle)


@dataclass(frozen=True, slots=True)
class TextPipe:
    """A spawned text-mode child whose ``stdin``/``stdout`` pipes are both known present; ``stderr`` is discarded."""

    process: Popen[str]
    stdin: IO[str]
    stdout: IO[str]
    settle: Callable[[], None] = lambda: None

    def wait(self) -> int:
        """The child's exit status, once a contained git's checkout has been read again."""
        status = self.process.wait()
        self.settle()
        return status

    @classmethod
    def spawn(cls, cmd: Sequence[str], *, env: dict[str, str] | None = None, start_new_session: bool = False) -> Self:
        env, cwd = child_environment(env), child_directory(None)
        prepared = _prepared(cmd, env=env, cwd=cwd)
        process = subprocess.Popen(
            prepared.argv,
            start_new_session=start_new_session,
            stdin=PIPE,
            stdout=PIPE,
            stderr=DEVNULL,
            env=prepared.env,
            cwd=cwd,
            text=True,
            errors="replace",
        )
        return cls(process, cast("IO[str]", process.stdin), cast("IO[str]", process.stdout), prepared.settle)


def spawn_session_leader(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    stdio: tuple[ProcessStream, ProcessStream, ProcessStream] = (DEVNULL, None, None),
) -> Popen[str]:
    """Spawn a background process that LEADS its own process group.

    ``start_new_session=True`` makes the child a session/group leader, so the
    caller can ``os.killpg(os.getpgid(proc.pid), …)`` the WHOLE group (the child
    plus any grandchildren it spawns) on a deadline — an OS-level kill boundary a
    plain :func:`spawn` cannot give. ``stdio[0]`` defaults to ``DEVNULL`` so a detached
    process cannot block on the parent's input. ``env``
    replaces the child's environment when given (pass ``{**environ(), …}`` to extend).
    """
    _unwaited(cmd)
    env, cwd = child_environment(env), child_directory(cwd)
    prepared = _prepared(cmd, env=env, cwd=cwd)
    return subprocess.Popen(
        prepared.argv,
        env=prepared.env,
        cwd=str(cwd) if cwd is not None else None,
        stdin=stdio[0],
        stdout=stdio[1],
        stderr=stdio[2],
        start_new_session=True,
        text=True,
        errors="replace",
    )
