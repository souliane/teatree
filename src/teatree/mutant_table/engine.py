import fcntl
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import tomllib
from collections import defaultdict
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from teatree.mutant_table.change import ChangeSet
from teatree.mutant_table.receipt import MutantTable, store_path
from teatree.quality.kill_matrix import KillRow
from teatree.quality.mutation_plugins import INJECTED_PLUGINS_DIR
from teatree.quality.mutation_run import parse_results
from teatree.quality.pytest_resource_contract import PARENT_SLOTS_AND_OPTIONS, nested_pytest_env
from teatree.utils.git_containment.checkout_content import refuse_checkout_content
from teatree.utils.git_run import run_strict
from teatree.utils.git_worktree import worktree_remove
from teatree.utils.run import CompletedProcess, TimeoutExpired, run_allowed_to_fail

ENGINE = "mutmut-one-run"
HEARTBEAT_SECONDS = 30
_KILL_PLUGIN = "t3_kill_recorder"
_UNCHECKED = re.compile(r": not checked$", re.MULTILINE)


class MeasureError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Runners:
    mutmut: tuple[str, ...]
    pytest: tuple[str, ...]

    @classmethod
    def for_checkout(cls, checkout: Path) -> "Runners":
        refuse_checkout_content(f"the mutation run in {checkout}")
        groups = tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8")).get("dependency-groups", {})
        if "mutation" in groups:
            return cls(("uv", "run", "--group", "mutation", "mutmut"), ("uv", "run", "--group", "mutation", "pytest"))
        extras = ("--with", "mutmut", "--with", "pytest")
        return cls(("uv", "run", *extras, "mutmut"), ("uv", "run", *extras, "pytest"))

    @classmethod
    def of_this_interpreter(cls) -> "Runners":
        return cls((sys.executable, "-m", "mutmut"), (sys.executable, "-m", "pytest"))


@contextmanager
def _exclusive(repo: Path) -> Generator[None]:
    lock = store_path(repo, "measure.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as busy:
            msg = f"another mutant-table measure holds {lock}"
            raise MeasureError(msg) from busy
        yield


@contextmanager
def _scratch_checkout(repo: Path, head: str) -> Generator[tuple[Path, Path]]:
    root = Path(tempfile.mkdtemp(prefix="mutant-table-"))
    checkout = root / "checkout"
    run_strict(repo=str(repo), args=["worktree", "add", "--detach", str(checkout), head])
    try:
        yield root, checkout
    finally:
        worktree_remove(str(repo), str(checkout))
        shutil.rmtree(root, ignore_errors=True)


@contextmanager
def _heartbeat(announce: Callable[[str], None], label: str) -> Generator[None]:
    stopped = threading.Event()
    started = time.monotonic()

    def beat() -> None:
        while not stopped.wait(HEARTBEAT_SECONDS):
            announce(f"{label}: still measuring ({int(time.monotonic() - started)}s)")

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()


def _top_dir(path: str) -> str:
    return f"{PurePosixPath(path).parts[0]}/"


def _ini_list(values: list[str] | tuple[str, ...]) -> str:
    return "\n    " + "\n    ".join(values)


def mutmut_config(change: ChangeSet) -> str:
    copied = sorted({_top_dir(path) for path in (*change.source_files, *change.pool_files)})
    return (
        "[mutmut]\n"
        f"paths_to_mutate ={_ini_list(change.source_files)}\n"
        f"also_copy ={_ini_list(copied)}\n"
        f"pytest_add_cli_args ={_ini_list(['-p', 'no:cacheprovider', '-p', _KILL_PLUGIN, '--maxfail=100000'])}\n"
        f"pytest_add_cli_args_test_selection ={_ini_list(change.pool_files)}\n"
    )


def _announce_on_stderr(message: str) -> None:
    sys.stderr.write(f"mutant-table: {message}\n")


@dataclass(slots=True)
class MutantRun:
    change: ChangeSet
    runners: Runners | None = None
    timeout_seconds: int = 3600
    max_children: int = 4
    announce: Callable[[str], None] = _announce_on_stderr

    def measure(self) -> MutantTable:
        if (carried := self._carried_forward()) is not None:
            self.announce("reused the rows of the earlier measurement; no mutation run needed")
            return carried
        with _exclusive(self.change.repo), _scratch_checkout(self.change.repo, self.change.head) as (root, checkout):
            runners = self.runners or Runners.for_checkout(checkout)
            plugins = root / "plugins"
            shutil.copytree(INJECTED_PLUGINS_DIR, plugins)
            kill_log = root / "kills.log"
            env = nested_pytest_env(
                keep=PARENT_SLOTS_AND_OPTIONS,
                PYTHONPATH=os.pathsep.join(filter(None, [str(plugins), os.environ.get("PYTHONPATH", "")])),
                FACTORY_KILL_LOG=str(kill_log),
                OBJC_DISABLE_INITIALIZE_FORK_SAFETY="YES",
            )
            mutants = self._run_mutmut(runners, checkout, env)
            return self._table(kill_log, mutants)

    def _carried_forward(self) -> MutantTable | None:
        earlier = MutantTable.read(self.change.repo)
        if earlier is None or earlier.blobs != self.change.blobs or not self.change.pool:
            return None
        rows = {row.node: row for row in earlier.rows}
        for node, fingerprint in self.change.pool.items():
            if node not in rows or earlier.hashes.get(node) != fingerprint:
                return None
        kept = tuple(rows[node] for node in sorted(self.change.pool))
        return MutantTable(self.change.head, self.change.base, ENGINE, kept, dict(self.change.pool), self.change.blobs)

    def _supervise(
        self, command: tuple[str, ...], checkout: Path, env: dict[str, str], label: str
    ) -> CompletedProcess[str]:
        with _heartbeat(self.announce, label):
            try:
                result = run_allowed_to_fail(
                    command, expected_codes=None, cwd=checkout, env=env, timeout=self.timeout_seconds
                )
            except TimeoutExpired as stopped:
                msg = f"{label} ran past {self.timeout_seconds}s and was stopped"
                raise MeasureError(msg) from stopped
        return result

    def _run_mutmut(self, runners: Runners, checkout: Path, env: dict[str, str]) -> list[str]:
        if not self.change.source_files:
            return []
        (checkout / "setup.cfg").write_text(mutmut_config(self.change), encoding="utf-8")
        ran = self._supervise(
            (*runners.mutmut, "run", "--max-children", str(self.max_children)), checkout, env, "mutmut"
        ).stdout
        results = self._supervise((*runners.mutmut, "results", "--all=1"), checkout, env, "mutmut results").stdout
        if unchecked := len(_UNCHECKED.findall(results)):
            said = "\n".join(ran.strip().splitlines()[-15:])
            msg = f"mutmut left {unchecked} mutant(s) unchecked; its run ended:\n{said}\n{results[-300:]}"
            raise MeasureError(msg)
        parsed = parse_results(results)
        return sorted({*parsed.killed, *parsed.survived})

    def _table(self, kill_log: Path, mutants: list[str]) -> MutantTable:
        ran: set[str] = set()
        killed_by: dict[str, set[str]] = defaultdict(set)
        lines = kill_log.read_text(encoding="utf-8").splitlines() if kill_log.is_file() else []
        for line in lines:
            first, _, node = line.partition("\t")
            if first == "ran":
                ran.add(node)
            elif node in self.change.pool:
                killed_by[node].add(first)
        rows: list[KillRow] = []
        for node in sorted(self.change.pool):
            if node not in ran or not mutants:
                rows.append(KillRow(node, (), (), (), ()))
                continue
            killed = tuple(sorted(killed_by[node] & set(mutants)))
            rows.append(KillRow(node, killed, tuple(m for m in mutants if m not in killed), (), ()))
        change = self.change
        return MutantTable(change.head, change.base, ENGINE, tuple(rows), dict(change.pool), change.blobs)
