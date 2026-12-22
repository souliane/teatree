"""Reading a reference back: only a bounded regular file is read, and a malformed reference fails, never raises."""

import os
from pathlib import Path

import pytest

from teatree.owner_asks import verify
from teatree.owner_asks.verify import ReadBack, ReadBackError, read_back, read_each


def read(ref: str, kind: str = "file") -> ReadBack:
    (reading,) = read_each([{"kind": kind, "ref": ref}])
    return reading


def test_a_regular_file_reads_back_as_its_digest(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    report.write_text("the review is finished\n", encoding="utf-8")

    reading = read(str(report))

    assert (reading.failure, reading.observed.startswith("sha256:")) == ("", True)


@pytest.mark.timeout(20)
def test_a_pipe_is_refused_without_waiting_for_a_writer(tmp_path: Path) -> None:
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)

    reading = read(str(pipe))

    assert reading.observed == ""
    assert "not a regular file" in reading.failure


@pytest.mark.parametrize(("kind", "ref"), [("file", "/dev/null"), ("snippet", "/dev/null:1")])
def test_a_device_is_refused(kind: str, ref: str) -> None:
    reading = read(ref, kind)

    assert reading.observed == ""
    assert "not a regular file" in reading.failure


def test_a_file_larger_than_a_read_back_may_be_is_refused(tmp_path: Path) -> None:
    dump = tmp_path / "dump.bin"
    with dump.open("wb") as handle:
        handle.truncate(verify.READ_BACK_MAX_BYTES + 1)

    reading = read(str(dump))

    assert reading.observed == ""
    assert "larger than" in reading.failure


@pytest.mark.parametrize("kind", ["file", "snippet"])
def test_a_reference_with_a_nul_byte_fails_instead_of_raising(kind: str) -> None:
    reading = read("/tmp/report\x00.md:1" if kind == "snippet" else "/tmp/report\x00.md", kind)

    assert reading.observed == ""
    assert reading.failure


def test_a_direct_read_back_of_a_path_with_a_nul_byte_is_a_read_back_error() -> None:
    with pytest.raises(ReadBackError, match="null"):
        read_back("file", "/tmp/report\x00.md")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    inside = tmp_path / "workspace"
    inside.mkdir()
    (tmp_path / "outside.txt").write_text("not the run's to read\n", encoding="utf-8")
    (inside / "report.md").write_text("the review is finished\n", encoding="utf-8")
    return inside


def read_in(workspace: Path, ref: str, kind: str = "file") -> ReadBack:
    (reading,) = read_each([{"kind": kind, "ref": ref}], workspace=workspace)
    return reading


@pytest.mark.parametrize("kind", ["file", "snippet"])
def test_a_link_in_the_workspace_to_a_file_outside_it_is_not_read(workspace: Path, kind: str) -> None:
    (workspace / "link.md").symlink_to(workspace.parent / "outside.txt")

    reading = read_in(workspace, f"{workspace / 'link.md'}{':1' if kind == 'snippet' else ''}", kind)

    assert reading.observed == ""
    assert "outside the workspace" in reading.failure


def test_a_path_that_climbs_out_of_the_workspace_is_not_read(workspace: Path) -> None:
    reading = read_in(workspace, f"{workspace}/../outside.txt")

    assert reading.observed == ""
    assert "outside the workspace" in reading.failure


def test_a_file_in_the_workspace_is_read_whichever_link_names_the_workspace(workspace: Path) -> None:
    alias = workspace.parent / "alias"
    alias.symlink_to(workspace)

    reading = read_in(alias, str(alias / "report.md"))

    assert (reading.failure, reading.ref) == ("", str((workspace / "report.md").resolve()))
    assert reading.observed.startswith("sha256:")


def test_a_read_back_never_follows_a_link_at_its_last_name(workspace: Path) -> None:
    (workspace / "link.md").symlink_to(workspace / "report.md")

    with pytest.raises(ReadBackError, match="cannot read"):
        read_back("file", str(workspace / "link.md"))
