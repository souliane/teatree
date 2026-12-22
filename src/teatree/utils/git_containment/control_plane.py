"""Every git argv the control plane starts: pinned always, contained where runs write the checkouts.

Uncontained, a git keeps the repository's own gate hooks on the verbs that fire them and runs no fsmonitor. Contained
(``in_control_plane``), it runs nothing the checkout's configuration, hooks or attributes name, a repository setting
outside the allowlist refuses the command, and a gate hook it would skip refuses the verb unless the caller's typed
word (``argv.Hooks``) says the hooks already ran elsewhere or the merge may only fast-forward.
"""

import contextlib
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from pathlib import Path
from typing import Final, NamedTuple

from teatree.deploy_roles import in_control_plane
from teatree.utils.git_containment.argv import (
    GATE_HOOKS,
    GATE_VERBS,
    VALUE_OPTIONS,
    ArgvRefusalError,
    Hooks,
    exempt,
    gate_verb,
    is_git,
    said,
    verb_index,
    with_hooks_word,
)
from teatree.utils.git_containment.drift import Quarantine, Snapshot
from teatree.utils.git_containment.judged_config import COMMON_DIRECTORY, JudgedConfig, reads_a_copy
from teatree.utils.git_containment.mirror import ENVIRONMENT, MirrorRoot
from teatree.utils.git_containment.program_options import program_word
from teatree.utils.git_containment.repository import (
    FORCED,
    HELPER_KEY,
    TRUSTED_PATH,
    Contained,
    GuardRefusalError,
    git_directories,
    overrides,
    refusal,
    repository_entries,
    submodule_entries,
    trusted_entries,
)

#: The exit status of a git the control plane refused to start, the same the privileged wrapper reports.
REFUSED_STATUS: Final = 127
REPOSITORY_OPTIONS: Final = frozenset({"-C", "--git-dir", "--work-tree"})
READER_VERBS: Final = frozenset({"config", "rev-parse"})
HOOKS_PATH_KEY: Final = "core.hooksPath"
FSMONITOR_KEY: Final = "core.fsmonitor"
_FORCED_VALUES: Final = dict(FORCED)
_FSMONITOR_OFF: Final = ("-c", f"{FSMONITOR_KEY}={_FORCED_VALUES[FSMONITOR_KEY]}")
_HOOKS_OFF: Final = ("-c", f"{HOOKS_PATH_KEY}={_FORCED_VALUES[HOOKS_PATH_KEY]}")
_PROBE_SECONDS: Final = 5.0


class ControlPlaneRefusalError(RuntimeError):
    """The control plane would not start this git; it carries what a failed git would have returned."""

    def __init__(self, reason: str, returncode: int = REFUSED_STATUS, stdout: str = "") -> None:
        super().__init__(reason)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = reason


class PreparedGit(NamedTuple):
    argv: list[str]
    env: dict[str, str] | None
    timeout: float | None
    settle: Callable[[], None] = lambda: None

    @contextlib.contextmanager
    def settled(self) -> Generator[None]:
        """Settle once the git started inside has ended, however it ended: its exit, a deadline or an interruption."""
        try:
            yield
        finally:
            self.settle()


def _verb(cmd: Sequence[str]) -> str | None:
    index = verb_index(cmd)
    return cmd[index] if index is not None else None


class Pins:
    """The uncontained pins: no fsmonitor anywhere, and the repository's own hooks only on the gate verbs."""

    @staticmethod
    def argv(cmd: Sequence[str], *, hooks_path: str | None = None) -> list[str]:
        if not is_git(cmd):
            return list(cmd)
        verb = _verb(cmd)
        if verb in GATE_VERBS:
            if hooks_path is None:
                msg = "hook-bearing git commands need a preflighted hooks path"
                raise ValueError(msg)
            pins: tuple[str, ...] = (*_FSMONITOR_OFF, "-c", f"{HOOKS_PATH_KEY}={hooks_path}")
        elif verb in READER_VERBS:
            pins = _FSMONITOR_OFF
        else:
            pins = (*_FSMONITOR_OFF, *_HOOKS_OFF)
        index = verb_index(cmd)
        insert_at = index if index is not None else len(cmd)
        return [*cmd[:insert_at], *pins, *cmd[insert_at:]]

    @staticmethod
    def _probe(
        argv: list[str], env: Mapping[str, str] | None, cwd: str | Path | None, timeout: float
    ) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            argv,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )

    @classmethod
    def _trusted_hooks_path(
        cls,
        cmd: Sequence[str],
        common_dir: str,
        *,
        env: Mapping[str, str] | None,
        cwd: str | Path | None,
        timeout: float,
    ) -> str:
        index = verb_index(cmd) or len(cmd)
        probe = cls._probe(
            [*cmd[:index], *_FSMONITOR_OFF, "config", "--show-scope", "--get", HOOKS_PATH_KEY], env, cwd, timeout
        )
        if probe.returncode not in {0, 1}:
            raise ControlPlaneRefusalError(probe.stderr, probe.returncode, probe.stdout)
        default = str(Path(common_dir) / "hooks")
        if probe.returncode == 1:
            return default
        scope, separator, configured = probe.stdout.rstrip("\n").partition("\t")
        if not separator or not configured or "\n" in configured:
            msg = "invalid core.hooksPath probe result"
            raise ControlPlaneRefusalError(msg, 1, probe.stdout)
        if scope in {"system", "global"} or (scope == "command" and configured == _FORCED_VALUES[HOOKS_PATH_KEY]):
            return configured
        if Path(configured).is_absolute() and Path(configured).resolve() == Path(default).resolve():
            return default
        msg = f"untrusted {scope} core.hooksPath on control-plane git write"
        raise ControlPlaneRefusalError(msg, 1)

    @classmethod
    def prepare(
        cls, cmd: Sequence[str], *, env: dict[str, str] | None, cwd: str | Path | None, timeout: float | None
    ) -> PreparedGit:
        if not (is_git(cmd) and _verb(cmd) in GATE_VERBS):
            return PreparedGit(cls.argv(cmd), env, timeout)
        index = verb_index(cmd) or len(cmd)
        started = time.monotonic()
        probe = cls._probe(
            [
                cmd[0],
                *cmd[1:index],
                *_FSMONITOR_OFF,
                *_HOOKS_OFF,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            env,
            cwd,
            _probe_timeout(cmd, timeout, started),
        )
        common_dir = probe.stdout.removesuffix("\n")
        if probe.returncode != 0 or not common_dir or "\n" in common_dir or not Path(common_dir).is_absolute():
            raise ControlPlaneRefusalError(probe.stderr, probe.returncode or 1, probe.stdout)
        hooks_path = cls._trusted_hooks_path(
            cmd, common_dir, env=env, cwd=cwd, timeout=_probe_timeout(cmd, timeout, started)
        )
        return PreparedGit(cls.argv(cmd, hooks_path=hooks_path), env, _remaining(cmd, timeout, started))


def _probe_timeout(cmd: Sequence[str], timeout: float | None, started: float) -> float:
    if timeout is None:
        return _PROBE_SECONDS
    remaining = timeout - (time.monotonic() - started)
    if remaining <= 0:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return min(remaining, _PROBE_SECONDS)


def _remaining(cmd: Sequence[str], timeout: float | None, started: float) -> float | None:
    if timeout is None:
        return None
    if (remaining := timeout - (time.monotonic() - started)) <= 0:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return remaining


class Containment:
    """The contained git: the checkout's configuration read first, then neutralised on the git's own command line."""

    @staticmethod
    def real_git(program: str) -> str:
        found = program if Path(program).is_absolute() else shutil.which(program, path=TRUSTED_PATH)
        if found is None or not os.access(found, os.X_OK):
            msg = f"no executable git on {TRUSTED_PATH}, and the control plane will not run git without its overrides"
            raise ControlPlaneRefusalError(msg)
        return found

    @staticmethod
    def repository_options(global_options: Sequence[str], cwd: str | Path | None) -> list[str]:
        options = ["-C", str(cwd)] if cwd is not None else []
        index = 0
        while index < len(global_options):
            token = global_options[index]
            name, equals, _value = token.partition("=")
            if token in REPOSITORY_OPTIONS:
                options += global_options[index : index + 2]
            elif equals and name in REPOSITORY_OPTIONS - {"-C"}:
                options.append(token)
            index += 2 if token in VALUE_OPTIONS else 1
        return options

    @staticmethod
    def kept_helpers(env: Mapping[str, str], global_options: Sequence[str]) -> list[tuple[str, str]]:
        """The caller's own helper entries, in git's order (its environment, then its ``-c``): code wrote them."""
        count = env.get("GIT_CONFIG_COUNT", "")
        numbered = range(int(count)) if count.isdigit() else range(0)
        from_env = [(env.get(f"GIT_CONFIG_KEY_{n}", ""), env.get(f"GIT_CONFIG_VALUE_{n}", "")) for n in numbered]
        pairs = [global_options[i + 1] for i, word in enumerate(global_options[:-1]) if word == "-c"]
        from_argv = [(name, value) for name, _equals, value in (pair.partition("=") for pair in pairs)]
        return [(name, value) for name, value in (*from_env, *from_argv) if HELPER_KEY.match(name)]

    @staticmethod
    def hook_directories(
        real: str, common: Path, repository: Sequence[tuple[str, str]], env: Mapping[str, str], cwd: str | Path | None
    ) -> list[Path]:
        configured = [value for name, value in repository if name.lower() == HOOKS_PATH_KEY.lower()]
        configured += [value for name, value in trusted_entries(real, env) if name.lower() == HOOKS_PATH_KEY.lower()]
        bases = (common.parent, Path(cwd) if cwd is not None else Path.cwd())
        found = [common / "hooks"]
        for value in filter(None, configured):
            found += [Path(value)] if Path(value).is_absolute() else [base / value for base in bases]
        return found

    @staticmethod
    def skipped_gate_hooks(verb: str | None, hooks: Hooks | None, directories: Sequence[Path]) -> list[str]:
        if verb not in GATE_HOOKS or exempt(verb, hooks):
            return []
        return sorted(
            {hook for directory in directories for hook in GATE_HOOKS[verb] if os.access(directory / hook, os.X_OK)}
        )

    @classmethod
    def _assert_may_start(
        cls,
        snapshot: Snapshot,
        directories: tuple[Path, Path] | None,
        words: Sequence[str],
        cwd: str | Path | None,
        said_hooks: Hooks | None,
    ) -> None:
        if (reason := cls._start_refusal(snapshot, directories, words, cwd, said_hooks)) is not None:
            raise ControlPlaneRefusalError(reason)

    @classmethod
    def _start_refusal(
        cls,
        snapshot: Snapshot,
        directories: tuple[Path, Path] | None,
        words: Sequence[str],
        cwd: str | Path | None,
        said_hooks: Hooks | None,
    ) -> str | None:
        if directories is not None and (held := Quarantine.holds(directories[1])):
            return held
        if (reason := refusal(snapshot.repository, snapshot.submodules)) is not None:
            return reason
        if directories is None or not words:
            return None
        hooks = cls.hook_directories(snapshot.real, directories[1], snapshot.repository, snapshot.env, cwd)
        if skipped := cls.skipped_gate_hooks(gate_verb(words), said_hooks, hooks):
            return (
                f"git {words[0]} here would not run the repository's {', '.join(skipped)} hook(s); run them in a slot "
                "and say so with Hooks.RAN_ELSEWHERE"
            )
        return None

    @classmethod
    def prepare(
        cls, cmd: Sequence[str], *, env: dict[str, str] | None, cwd: str | Path | None, hooks: Hooks | None
    ) -> PreparedGit:
        real = cls.real_git(cmd[0])
        index = verb_index(cmd)
        global_options, words = (list(cmd[1:index]), list(cmd[index:])) if index is not None else (list(cmd[1:]), [])
        read_env = dict(os.environ if env is None else env)
        options = cls.repository_options(global_options, cwd)
        judged: JudgedConfig | None = None
        try:
            directories = git_directories(real, options, read_env)
            if directories is not None and reads_a_copy(words):
                judged = JudgedConfig.of(real, directories, read_env, words)
            snapshot = Snapshot(
                real,
                options,
                read_env,
                repository_entries(real, options, read_env, judged.config if judged else None),
                submodule_entries(real, options, read_env),
                judged.config if judged else None,
            )
            cls._assert_may_start(snapshot, directories, words, cwd, hooks)
            local = [*snapshot.repository, *snapshot.submodules]
            settings = overrides(real, local, read_env, cls.kept_helpers(read_env, global_options))
            if judged is not None and directories is not None:
                global_options += judged.bare_options(directories[0], snapshot.repository)
        except BaseException as exc:
            if judged is not None:
                judged.close(keep_changes=False)
            if isinstance(exc, GuardRefusalError):
                raise ControlPlaneRefusalError(str(exc)) from exc
            raise
        argv = [real, *global_options, *settings, *words] if index is not None else [real, *settings, *global_options]
        verb = words[0] if words else None
        own_directory = {COMMON_DIRECTORY: str(judged.directory)} if judged is not None else {}
        environment = {**read_env, **Contained.environment(verb), **own_directory}
        return PreparedGit(argv, environment, None, cls._settler(snapshot, judged, verb))

    @staticmethod
    def _settler(snapshot: Snapshot, judged: JudgedConfig | None, verb: str | None) -> Callable[[], None]:
        settle = snapshot.settler(verb)
        if judged is None:
            return settle

        def settle_and_close() -> None:
            unchanged = False
            try:
                settle()
                unchanged = True
            finally:
                judged.close(keep_changes=unchanged)

        return settle_and_close


def prepare(
    cmd: Sequence[str], *, env: dict[str, str] | None, cwd: str | Path | None, timeout: float | None
) -> PreparedGit:
    """The argv, environment and deadline a control-plane child starts with; only a git argv is changed."""
    if not is_git(cmd):
        return PreparedGit(list(cmd), env, timeout)
    if (named := program_word(cmd)) is not None:
        msg = f"git reads {named!r} as an option that runs a program or writes a file, which no factory git is given"
        raise ControlPlaneRefusalError(msg)
    try:
        argv = with_hooks_word(cmd)
    except ArgvRefusalError as exc:
        raise ControlPlaneRefusalError(str(exc)) from exc
    if not in_control_plane():
        return _in_a_copy(Pins.prepare(argv, env=env, cwd=cwd, timeout=timeout), cmd, cwd)
    return _in_a_copy(Containment.prepare(argv, env=env, cwd=cwd, hooks=said(cmd))._replace(timeout=timeout), cmd, cwd)


def _in_a_copy(prepared: PreparedGit, cmd: Sequence[str], cwd: str | Path | None) -> PreparedGit:
    """*prepared*, with the copies' own settings and environment when its repository is a repository copy."""
    index = verb_index(cmd)
    if (pins := MirrorRoot.pins(cmd[1:index] if index is not None else cmd[1:], cwd)) is None:
        return prepared
    at = verb_index(prepared.argv)
    at = len(prepared.argv) if at is None else at
    env = {**(os.environ if prepared.env is None else prepared.env), **ENVIRONMENT}
    return prepared._replace(argv=[*prepared.argv[:at], *pins, *prepared.argv[at:]], env=env)
