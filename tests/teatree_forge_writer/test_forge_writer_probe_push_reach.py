"""The push-reach row reads a process table and a PATH; here the table is a fake /proc and the shim directory is real."""

import dataclasses
import itertools
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.agent_sandbox import git_guard
from teatree.agent_sandbox.git_guard_deployment import DEFAULT_REAL_GIT
from teatree.box_probe.box_probe_rows import State
from teatree.deploy_layout import PRIV_BIN
from teatree.forge_writer.probe import push_reach
from teatree.forge_writer.probe.push_reach import REAL_GIT, TRUSTED_PATH, push_reach_row
from tests._test_home import home_under

NOBODY = 65534
OWNER = str(os.getuid())
OTHER = str(os.getuid() + 1)
TOKEN_VALUE = "value-that-must-never-be-printed"


def _git_in(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / "git"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    return directory


@dataclass
class Box:
    root: Path

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def proc(self) -> Path:
        return self.root / "proc"

    @property
    def shim(self) -> Path:
        return self.root / "image" / "priv-bin"

    @property
    def system(self) -> Path:
        return self.root / "system" / "bin"

    @property
    def home_bin(self) -> Path:
        return self.home / ".local" / "bin"

    @property
    def interpreter(self) -> Path:
        return self.root / "image" / "python" / "bin" / "python3.13"

    @property
    def launcher(self) -> Path:
        return self.root / "image" / "venv" / "bin" / "python"

    def path(self, *directories: Path) -> str:
        return os.pathsep.join(str(directory) for directory in directories)

    def process(
        self, pid: str, *, uid: str, path: str, comm: str = "worker", extra: dict[str, str] | Sequence[str] = ()
    ) -> None:
        """Start a fake process; *extra* is a mapping of variables, or the raw ``NAME=value`` records in their order."""
        folder = self.proc / pid
        folder.mkdir(parents=True)
        records = [f"{name}={value}" for name, value in extra.items()] if isinstance(extra, dict) else list(extra)
        (folder / "environ").write_bytes(os.fsencode("\0".join([f"PATH={path}", f"HOME={self.home}", *records])))
        (folder / "status").write_text(f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n", encoding="utf-8")
        (folder / "comm").write_text(f"{comm}\n", encoding="utf-8")

    def runs(self, pid: str, exe: str, *arguments: str) -> None:
        folder = self.proc / pid
        (folder / "exe").symlink_to(exe)
        (folder / "cmdline").write_bytes("\0".join(arguments).encode() + b"\0")

    def without_environment(self, pid: str) -> None:
        (self.proc / pid / "environ").write_bytes(b"")

    def in_state(self, pid: str, state: str) -> None:
        status = self.proc / pid / "status"
        status.write_text(f"{status.read_text(encoding='utf-8')}State:\t{state}\n", encoding="utf-8")

    def child_of(self, pid: str, parent: str) -> None:
        status = self.proc / pid / "status"
        status.write_text(f"{status.read_text(encoding='utf-8')}PPid:\t{parent}\n", encoding="utf-8")


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    # A fake /proc names binaries this host may not have; whether a path is a root-owned system git is tested apart.
    monkeypatch.setattr(push_reach, "system_binary", lambda exe: exe in push_reach.SYSTEM_GITS)
    built = Box(tmp_path)
    home_under(built.root)
    built.proc.mkdir()
    (built.home / ".git-credentials").write_text("https://x:y@example.test\n", encoding="utf-8")
    _git_in(built.shim)
    _git_in(built.system)
    built.interpreter.parent.mkdir(parents=True)
    built.interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    built.launcher.parent.mkdir(parents=True)
    built.launcher.symlink_to(built.interpreter)
    monkeypatch.setattr(push_reach, "GUARD_LAUNCHER", str(built.launcher))
    return built


def test_a_reader_with_the_privileged_git_first_is_ok_and_a_process_that_cannot_read_it_is_not_judged(box: Box) -> None:
    box.process("11", uid=OWNER, path=box.path(box.shim, box.home_bin, box.system))
    box.process("12", uid=OTHER, path=box.path(_git_in(box.home_bin), box.shim))

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK
    assert "1 process" in row.detail


@pytest.mark.parametrize("planted", [True, False], ids=["a git planted there", "no git there yet"])
def test_the_home_bin_ahead_of_the_privileged_git_is_red_and_names_the_process(box: Box, *, planted: bool) -> None:
    if planted:
        _git_in(box.home_bin)
    else:
        box.home_bin.mkdir(parents=True)
    box.process("21", uid=OWNER, path=box.path(box.home_bin, box.shim, box.system), comm="agent")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "21 (agent)" in row.detail


def test_a_system_git_ahead_of_the_privileged_one_is_red(box: Box) -> None:
    box.process("31", uid=OWNER, path=box.path(box.system, box.shim))

    assert push_reach_row(table=box.proc, home=box.home).state is State.RED


def test_a_process_holding_the_credential_in_its_environment_is_judged_whatever_its_user_and_its_value_is_not_printed(
    box: Box,
) -> None:
    box.process("41", uid=OTHER, path=box.path(box.system), extra={"FACTORY_GITLAB_PUSH_TOKEN": TOKEN_VALUE})

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "41" in row.detail
    assert TOKEN_VALUE not in row.render()


def test_a_process_whose_environment_cannot_be_read_is_a_warning(box: Box) -> None:
    box.process("51", uid=OWNER, path=box.path(box.shim))
    (box.proc / "51" / "environ").unlink()

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.WARN
    assert "51" in row.detail


def test_a_process_table_that_lists_no_process_is_a_warning_and_not_a_clean_bill(box: Box) -> None:
    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.WARN
    assert "lists no process" in row.detail


def test_the_probe_reads_the_same_fixed_path_the_guard_execs_git_with() -> None:
    assert TRUSTED_PATH == git_guard.TRUSTED_PATH


def test_the_probe_reads_the_same_git_the_guard_runs() -> None:
    assert REAL_GIT == DEFAULT_REAL_GIT


GUARD_ENVIRONMENT = {"GIT_ATTR_SOURCE": git_guard.EMPTY_TREE, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_CONFIG_NOSYSTEM": "1"}
GUARD_MODULE = git_guard.__name__
GUARD_ARGUMENTS = ("python", "-P", "-S", "-m", GUARD_MODULE, "push")
LAUNCHER_ENVIRONMENT = {"PYTHONPATH": "/src/src"}


def _caller(box: Box, pid: str = "100") -> None:
    box.process(pid, uid=OWNER, path=box.path(box.shim, box.system), comm="agent")
    box.child_of(pid, "50")
    box.process("50", uid=OTHER, path=box.path(box.system), comm="init-shim")
    box.child_of("50", "1")


def _python(box: Box, pid: str, parent: str, **launch) -> None:
    box.process(
        pid,
        uid=OWNER,
        path=box.path(box.shim, box.system),
        comm="python3",
        extra=launch.get("extra", LAUNCHER_ENVIRONMENT),
    )
    box.child_of(pid, parent)
    box.runs(pid, launch.get("exe", str(box.launcher.resolve())), *launch.get("arguments", GUARD_ARGUMENTS))


def _guard(box: Box, pid: str = "110", parent: str = "100") -> None:
    _python(box, pid, parent)


def _is_guard(box: Box, pid: str) -> bool:
    *_, processes = push_reach.readers(box.proc, box.home)
    return push_reach._is_guard(processes[pid])


def _git(box: Box, pid: str, parent: str, *, exe: str = REAL_GIT, guard_environment: bool = True) -> None:
    box.process(pid, uid=OWNER, path=TRUSTED_PATH, comm="git", extra=GUARD_ENVIRONMENT if guard_environment else {})
    box.child_of(pid, parent)
    box.runs(pid, exe, "git", "push", "origin", "HEAD")


def test_a_system_git_started_by_the_caller_is_red_even_when_it_carries_the_guards_environment(box: Box) -> None:
    _caller(box)
    _git(box, "101", "100")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "101 (git)" in row.detail


def test_a_system_git_started_by_a_program_other_than_the_guard_is_red_even_when_it_carries_the_guards_environment(
    box: Box,
) -> None:
    _caller(box)
    _python(box, "140", "100", arguments=("python", "-m", "another.module"))
    _git(box, "141", "140")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "141 (git)" in row.detail


def test_a_git_the_guard_runs_as_its_child_is_ok(box: Box) -> None:
    _caller(box)
    _guard(box)
    _git(box, "111", "110", guard_environment=False)

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail


def test_a_helper_the_guards_git_started_is_ok(box: Box) -> None:
    _caller(box)
    _guard(box)
    _git(box, "101", "110")
    box.process("102", uid=OWNER, path=TRUSTED_PATH, comm="git-remote-http")
    box.child_of("102", "101")
    box.process("103", uid=OWNER, path=TRUSTED_PATH, comm="python3")
    box.child_of("103", "102")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail


OTHER_LAUNCHES = {
    "an interpreter copy elsewhere with the genuine arguments": lambda box: {
        "exe": str(box.root / "copy" / "python3.13")
    },
    "code run with -c ahead of the module option": lambda box: {
        "arguments": ("python", "-c", "pass", "-m", GUARD_MODULE)
    },
    "the module name after a script path": lambda box: {"arguments": ("python", "/tmp/run.py", "-m", GUARD_MODULE)},
    "another option ahead of the genuine ones": lambda box: {"arguments": ("python", "-B", *GUARD_ARGUMENTS[1:])},
    "a PYTHONPATH of another value": lambda box: {"extra": {"PYTHONPATH": str(box.root)}},
    "another PYTHON variable beside the launcher's": lambda box: {
        "extra": {**LAUNCHER_ENVIRONMENT, "PYTHONSTARTUP": "x"}
    },
    "no PYTHON variable at all": lambda box: {"extra": {}},
    "PYTHONPATH recorded twice, the other value first": lambda box: {"extra": ("PYTHONPATH=/x", "PYTHONPATH=/src/src")},
    "PYTHONPATH recorded twice, the launcher's value first": lambda box: {
        "extra": ("PYTHONPATH=/src/src", "PYTHONPATH=/x")
    },
    "the launcher's PYTHONPATH recorded twice": lambda box: {"extra": ("PYTHONPATH=/src/src", "PYTHONPATH=/src/src")},
    "a PYTHONPATH record that is not valid text": lambda box: {"extra": ("PYTHONPATH=/src/src\udcff",)},
}


def test_the_guard_is_recognised_by_its_launcher_interpreter_its_leading_options_and_the_launchers_environment(
    box: Box,
) -> None:
    _caller(box)
    _guard(box)
    _git(box, "111", "110", guard_environment=False)

    assert _is_guard(box, "110")
    assert push_reach_row(table=box.proc, home=box.home).state is State.OK


@pytest.mark.parametrize("launch", OTHER_LAUNCHES.values(), ids=OTHER_LAUNCHES.keys())
def test_a_process_launched_any_other_way_than_the_launcher_does_is_not_the_guard(box: Box, launch) -> None:
    _caller(box)
    _python(box, "110", "100", **launch(box))

    assert not _is_guard(box, "110")


@pytest.mark.parametrize("launch", OTHER_LAUNCHES.values(), ids=OTHER_LAUNCHES.keys())
def test_a_system_git_whose_parent_was_launched_any_other_way_is_red_even_with_the_guards_environment(
    box: Box, launch
) -> None:
    _caller(box)
    _python(box, "110", "100", **launch(box))
    _git(box, "111", "110")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "111 (git)" in row.detail


@pytest.mark.parametrize(
    "unread", [{"exe": ""}, {"arguments": ()}, {"python_records": None}], ids=["exe", "arguments", "environment"]
)
def test_a_process_whose_exe_arguments_or_environment_were_not_read_is_not_the_guard(
    box: Box, unread: dict[str, object]
) -> None:
    _caller(box)
    _guard(box)
    *_, processes = push_reach.readers(box.proc, box.home)

    assert not push_reach._is_guard(dataclasses.replace(processes["110"], **unread))


@pytest.mark.parametrize("refusal", ["the file is gone", "the read is refused"])
def test_a_system_git_whose_parent_environment_cannot_be_read_is_red(
    box: Box, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    _caller(box)
    _guard(box)
    _git(box, "111", "110", guard_environment=False)
    if refusal == "the file is gone":
        (box.proc / "110" / "environ").unlink()
    else:
        real = push_reach._environment

        def refused(process: Path) -> list[str]:
            if process.name == "110":
                raise PermissionError(process)
            return real(process)

        monkeypatch.setattr(push_reach, "_environment", refused)

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "111 (git)" in row.detail


def test_nothing_is_the_guard_where_the_launcher_does_not_exist(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    _caller(box)
    _guard(box)
    _git(box, "111", "110", guard_environment=False)
    monkeypatch.setattr(push_reach, "GUARD_LAUNCHER", str(box.root / "absent" / "python"))

    assert not _is_guard(box, "110")
    assert push_reach_row(table=box.proc, home=box.home).state is State.RED


def test_the_probe_reads_the_launch_the_privileged_git_wrapper_performs() -> None:
    wrapper = (Path(__file__).resolve().parents[2] / PRIV_BIN / "git").read_text(encoding="utf-8")

    assert f"exec {push_reach.GUARD_LAUNCHER} {' '.join(push_reach.GUARD_LAUNCH_OPTIONS)} " in wrapper
    for name, value in push_reach.GUARD_PYTHON_ENVIRONMENT.items():
        assert f"export {name}={value}\n" in wrapper


def test_a_program_named_git_on_the_fixed_path_that_is_not_the_system_git_is_red(box: Box) -> None:
    _caller(box)
    _git(box, "121", "100", exe=str(box.home_bin / "git"))

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "121 (git)" in row.detail


def test_the_system_git_started_without_the_guard_is_red(box: Box) -> None:
    _caller(box)
    _git(box, "131", "100", guard_environment=False)

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "131 (git)" in row.detail


def test_a_slot_process_holding_the_credential_without_the_privileged_git_is_red(box: Box) -> None:
    _caller(box)
    box.process("201", uid=OTHER, path=box.path(box.system), comm="sh", extra={"FACTORY_GITLAB_PUSH_TOKEN": "x"})
    box.child_of("201", "100")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "201 (sh)" in row.detail


def test_a_process_on_the_fixed_path_re_parented_to_init_is_red(box: Box) -> None:
    _git(box, "301", "1")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "301 (git)" in row.detail


def test_a_guarded_git_whose_caller_lacks_the_privileged_git_first_is_red(box: Box) -> None:
    box.process("400", uid=OTHER, path=box.path(box.system), comm="agent")
    box.child_of("400", "50")
    box.process("50", uid=OTHER, path=box.path(box.system), comm="init-shim")
    box.child_of("50", "1")
    _git(box, "401", "400")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "401" in row.detail


def test_a_program_git_started_with_its_exec_path_in_front_is_ok(box: Box) -> None:
    _caller(box)
    _guard(box)
    box.process("101", uid=OWNER, path=TRUSTED_PATH, comm="git", extra=GUARD_ENVIRONMENT)
    box.child_of("101", "110")
    box.runs("101", "/usr/lib/git-core/git", "git", "push")
    exec_path = f"/usr/lib/git-core{os.pathsep}{TRUSTED_PATH}"
    box.process("102", uid=OWNER, path=exec_path, comm="git-remote-http")
    box.child_of("102", "101")
    box.runs("102", "/usr/lib/git-core/git-remote-http", "git-remote-https", "origin")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail


def test_a_process_that_ends_mid_scan_is_skipped_not_reported(box: Box) -> None:
    _caller(box)
    (box.proc / "777").mkdir()
    real_iterdir = Path.iterdir

    def listing_then_gone(self: Path):  # the pid is listed, then its directory goes before it is read
        entries = list(real_iterdir(self))
        if self == box.proc:
            (box.proc / "777").rmdir()
        return iter(entries)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Path, "iterdir", listing_then_gone)
        row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert "777" not in row.detail


class TestWhichBinaryIsASystemGit:
    def test_a_git_a_user_other_than_root_owns_is_not(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        planted = tmp_path / "git"
        planted.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.geteuid() == 0:  # a root-run suite would otherwise own the file as root
            os.chown(planted, NOBODY, NOBODY)
        monkeypatch.setattr(push_reach, "SYSTEM_GITS", frozenset({str(planted)}))

        assert not push_reach.system_binary(str(planted))

    def test_a_path_outside_the_system_gits_is_not(self) -> None:
        assert not push_reach.system_binary("/bin/sh")


REREADS = push_reach.EXEC_REREADS
PAUSE = push_reach.EXEC_REREAD_PAUSE_SECONDS


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(push_reach, "time", SimpleNamespace(sleep=recorded.append))
    return recorded


def _environment_reads(
    monkeypatch: pytest.MonkeyPatch, pid: str, outcomes: Iterable[list[str] | type[OSError]]
) -> None:
    real = push_reach._environment
    scripted = iter(outcomes)

    def scripted_environment(process: Path) -> list[str]:
        outcome = next(scripted, None) if process.name == pid else None
        if outcome is None:
            return real(process)
        if isinstance(outcome, list):
            return outcome
        raise outcome(process)

    monkeypatch.setattr(push_reach, "_environment", scripted_environment)


def test_a_process_that_exited_and_waits_to_be_reaped_is_skipped_without_waiting(
    box: Box, pauses: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _caller(box)
    box.process("801", uid=OWNER, path=TRUSTED_PATH, comm="git")
    box.child_of("801", "110")
    box.in_state("801", "Z (zombie)")
    _environment_reads(monkeypatch, "801", itertools.repeat(PermissionError))

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert pauses == []


@pytest.mark.parametrize("refusals", [1, REREADS])
def test_a_process_caught_mid_exec_is_read_again_after_each_pause_until_it_settles(
    box: Box, pauses: list[float], monkeypatch: pytest.MonkeyPatch, refusals: int
) -> None:
    _caller(box)
    _guard(box)
    _git(box, "811", "110")
    box.in_state("811", "R (running)")
    _environment_reads(monkeypatch, "811", [PermissionError] * refusals)

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert pauses == [PAUSE] * refusals


def test_a_living_process_that_stays_unreadable_is_a_warning_once_the_wait_is_spent(
    box: Box, pauses: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    _caller(box)
    _git(box, "821", "100")
    box.in_state("821", "R (running)")
    _environment_reads(monkeypatch, "821", itertools.repeat(PermissionError))

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.WARN
    assert "821" in row.detail
    assert pauses == [PAUSE] * REREADS


def test_a_process_whose_environment_reads_empty_while_it_executes_is_read_again_and_not_judged_without_a_path(
    box: Box, pauses: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    box.process("831", uid=OWNER, path=box.path(box.shim))
    box.in_state("831", "R (running)")
    _environment_reads(monkeypatch, "831", [[]] * 3)

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert pauses == [PAUSE] * 3


@pytest.mark.parametrize(
    ("reads", "waits"),
    [([[]], 0), ([[], PermissionError], 1)],
    ids=["environment read empty", "environment read empty, then refused"],
)
def test_a_process_whose_exec_finishes_after_its_environment_read_is_read_again_and_not_judged_without_a_path(
    box: Box,
    pauses: list[float],
    monkeypatch: pytest.MonkeyPatch,
    reads: list[list[str] | type[OSError]],
    waits: int,
) -> None:
    box.process("871", uid=OWNER, path=box.path(box.shim))
    box.in_state("871", "R (running)")
    (box.proc / "871" / "cmdline").write_bytes(b"git\x00status\x00")
    _environment_reads(monkeypatch, "871", reads)

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert pauses == [PAUSE] * waits


def test_a_live_process_with_arguments_and_an_environment_still_empty_after_them_is_red_without_waiting(
    box: Box, pauses: list[float]
) -> None:
    box.process("841", uid=OWNER, path=box.path(box.shim), comm="sleep")
    box.without_environment("841")
    box.in_state("841", "S (sleeping)")
    (box.proc / "841" / "cmdline").write_bytes(b"sleep\x003\x00")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.RED
    assert "841 (sleep)" in row.detail
    assert pauses == []


def test_a_living_process_that_never_leaves_its_exec_is_a_warning_once_the_wait_is_spent_and_not_a_red_or_a_clean_bill(
    box: Box, pauses: list[float]
) -> None:
    box.process("851", uid=OWNER, path=box.path(box.shim))
    box.without_environment("851")
    box.in_state("851", "R (running)")

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.WARN
    assert "851" in row.detail
    assert pauses == [PAUSE] * REREADS


def test_a_process_of_another_user_with_no_environment_is_not_waited_for_or_reported(
    box: Box, pauses: list[float]
) -> None:
    box.process("861", uid=OTHER, path=box.path(box.shim))
    box.without_environment("861")
    box.in_state("861", "S (sleeping)")
    box.process("11", uid=OWNER, path=box.path(box.shim))

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert pauses == []


def test_a_running_process_of_another_user_whose_environment_is_refused_is_not_waited_for_or_reported(
    box: Box, pauses: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    box.process("881", uid=OTHER, path=box.path(box.shim))
    box.in_state("881", "R (running)")
    box.process("11", uid=OWNER, path=box.path(box.shim))
    _environment_reads(monkeypatch, "881", itertools.repeat(PermissionError))

    row = push_reach_row(table=box.proc, home=box.home)

    assert row.state is State.OK, row.detail
    assert pauses == []
