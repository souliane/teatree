"""The run folders: one per run, named by the run, kept across a worker restart, and one place that spells the name."""

import os
import re
import time
from pathlib import Path

import pytest

from teatree.agent_sandbox import run_directories
from teatree.agent_sandbox.demand import RUN_SOCKETS_DIR_SETTING
from teatree.agent_sandbox.run_directories import (
    FINISHED_KEEP_SECONDS,
    RUN_NAME,
    hand_back,
    new_run_name,
    prepare,
    remove,
    run_directory,
    sweep_finished,
)

REPO = Path(__file__).resolve().parents[2]
LATER = time.time() + 2 * FINISHED_KEEP_SECONDS
HOME = "src/teatree/agent_sandbox/run_directories.py"
SPELLING = re.compile(r"agent-run-(?:\{|\$\(|[0-9a-f]{8})")


def _names(root: Path) -> list[str]:
    return sorted(path.name for path in root.iterdir())


def test_a_new_run_name_is_a_run_name_and_never_repeats() -> None:
    names = {new_run_name() for _ in range(64)}

    assert len(names) == 64
    assert all(RUN_NAME.fullmatch(name) for name in names)


def test_a_run_folder_is_the_run_name_under_the_root(tmp_path: Path) -> None:
    name = new_run_name()

    assert run_directory(tmp_path, name) == tmp_path / name


@pytest.mark.parametrize("name", ["", "..", "agent-run-1", "agent-run-0a1b2c3d/../x", "seat-1", "agent-run-0A1B2C3D"])
def test_a_name_that_is_no_run_name_has_no_folder(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="is not a run name"):
        run_directory(tmp_path, name)


def test_the_worker_start_keeps_the_folders_of_runs_its_restart_did_not_end(tmp_path: Path) -> None:
    root = tmp_path / "run-sockets"
    running = root / new_run_name()
    running.mkdir(parents=True)
    (running / "runner.sock").write_text("", encoding="utf-8")

    prepare(root)

    assert (running / "runner.sock").is_file()
    assert sweep_finished(root, now=LATER) == []
    assert _names(root) == [], "the folder goes once its runner handed it back and the worker had time to read it"


def test_the_worker_start_makes_a_missing_directory(tmp_path: Path) -> None:
    prepare(tmp_path / "absent" / "run-sockets")

    assert (tmp_path / "absent" / "run-sockets").is_dir()


def test_the_worker_start_with_no_directory_named_makes_the_one_its_setting_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "run-sockets"
    monkeypatch.setenv(RUN_SOCKETS_DIR_SETTING, str(root))

    assert run_directories.main([]) == 0
    assert root.is_dir()


def _finished_run(root: Path) -> Path:
    folder = root / new_run_name()
    (folder / "outcome").mkdir(parents=True)
    (folder / "outcome" / "result.json").write_text("{}", encoding="utf-8")
    return folder


def test_a_handed_back_run_folder_goes_once_the_worker_has_had_time_to_read_it(tmp_path: Path) -> None:
    root = tmp_path / "run-sockets"
    finished = _finished_run(root)
    (root / "hook-mirrors").mkdir()

    assert sweep_finished(root) == []
    assert finished.is_dir(), "a job's result is read after its pod is gone"

    assert sweep_finished(root, now=LATER) == []
    assert _names(root) == ["hook-mirrors"]


def test_a_run_folder_its_runner_still_owns_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    in_flight = _finished_run(tmp_path)
    monkeypatch.setattr(run_directories.os, "getuid", lambda: in_flight.stat().st_uid + 1)

    assert sweep_finished(tmp_path, now=LATER) == []
    assert in_flight.is_dir()


def test_a_run_folder_the_sweep_cannot_remove_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stuck = _finished_run(tmp_path)

    def refuse(path: Path) -> None:
        raise PermissionError(path)

    monkeypatch.setattr(run_directories.shutil, "rmtree", refuse)

    assert sweep_finished(tmp_path, now=LATER) == [f"run directory {stuck} could not be removed: {stuck}"]


def test_a_sweep_of_a_missing_directory_finds_nothing(tmp_path: Path) -> None:
    assert sweep_finished(tmp_path / "absent", now=LATER) == []


def test_handing_a_folder_back_to_its_own_account_succeeds(tmp_path: Path) -> None:
    assert hand_back(tmp_path, os.getuid(), os.getgid()) == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root may give a folder to any account")
def test_a_folder_that_cannot_be_handed_back_says_why(tmp_path: Path) -> None:
    assert hand_back(tmp_path, os.getuid() + 1, os.getgid()).startswith(f"run directory {tmp_path} could not be")


def test_removing_a_folder_that_is_already_gone_says_nothing(tmp_path: Path) -> None:
    assert remove(tmp_path / new_run_name()) == ""


def test_no_deployed_file_but_the_home_spells_a_run_name() -> None:
    spelled = {
        str(path.relative_to(REPO))
        for root in ("src", "deploy")
        for path in (REPO / root).rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".sh", ".yml", ".yaml"}
        and SPELLING.search(path.read_text(encoding="utf-8", errors="ignore"))
    }

    assert spelled == set()
    assert run_directories.__file__.endswith(HOME)
