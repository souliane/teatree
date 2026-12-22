# test-path: cross-cutting — the subject is a scripts/ci script that reads the durations home.
"""The shards' seconds are summed per test file and layered over the committed durations, behind a drift gate."""

import json
from pathlib import Path

import pytest

from scripts.ci.durations_refresh import decide_refresh, main, merge_slices, prune_absent_files, seconds_per_file
from teatree.quality.durations_file import DURATIONS_PATH


def _write(path: Path, data: dict[str, float]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in ("tests/test_a.py", "tests/test_b.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    _write(tmp_path / DURATIONS_PATH, {"tests/test_a.py": 1.0, "tests/test_b.py": 10.0})
    return tmp_path


def test_a_shard_slice_is_summed_per_test_file() -> None:
    recorded = {"tests/test_a.py::t1": 0.5, "tests/test_a.py::t2": 0.25, "tests/test_b.py::T::t": 3.0}

    assert seconds_per_file(recorded) == {"tests/test_a.py": 0.8, "tests/test_b.py": 3.0}


def test_a_leg_that_uploaded_nothing_or_recorded_nothing_is_named_and_adds_nothing(tmp_path: Path) -> None:
    fresh = _write(tmp_path / "fresh.json", {"tests/test_a.py::t": 2.0})
    empty = _write(tmp_path / "empty.json", {})
    absent = tmp_path / "absent.json"

    merge = merge_slices([fresh, empty, absent])

    assert merge.fresh == {"tests/test_a.py": 2.0}
    assert merge.unrecorded == [empty]
    assert merge.missing == [absent]


def test_a_file_gone_from_the_tree_is_pruned(tree: Path) -> None:
    kept, pruned = prune_absent_files({"tests/test_a.py": 1.0, "tests/gone.py": 2.0}, root=tree)

    assert kept == {"tests/test_a.py": 1.0}
    assert pruned == ["tests/gone.py"]


@pytest.mark.parametrize(
    ("merged", "refresh"),
    [
        ({"tests/test_a.py": 1.0, "tests/test_b.py": 10.0}, False),
        ({"tests/test_a.py": 1.1, "tests/test_b.py": 10.1}, False),
        ({"tests/test_a.py": 3.0, "tests/test_b.py": 12.0}, True),
        ({"tests/test_a.py": 1.0}, True),
        ({"tests/test_a.py": 1.0, "tests/test_b.py": 10.0, "tests/test_c.py": 0.1}, True),
    ],
    ids=["unchanged", "jitter", "drift", "file-removed", "file-added"],
)
def test_a_refresh_is_decided_by_the_test_files_and_the_drift(merged: dict[str, float], *, refresh: bool) -> None:
    committed = {"tests/test_a.py": 1.0, "tests/test_b.py": 10.0}

    assert decide_refresh(committed, merged).should_refresh is refresh


def test_a_refresh_layers_the_fresh_files_over_the_committed_ones_and_says_so(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    fresh = _write(tmp_path / "slices" / "1.json", {"tests/test_a.py::t": 6.0})

    assert main(["--root", str(tree), str(fresh)]) == 0

    written = (tree / DURATIONS_PATH).read_text(encoding="utf-8")
    assert json.loads(written) == {"tests/test_a.py": 6.0, "tests/test_b.py": 10.0}
    assert written == json.dumps(json.loads(written), sort_keys=True, indent=1) + "\n"
    assert output.read_text(encoding="utf-8") == "refresh=true\n"
    assert "refresh=true" in capsys.readouterr().out


def test_jitter_leaves_the_committed_file_alone(tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    before = (tree / DURATIONS_PATH).read_text(encoding="utf-8")
    fresh = _write(tmp_path / "slices" / "1.json", {"tests/test_a.py::t": 1.1})

    assert main(["--root", str(tree), str(fresh)]) == 0

    assert (tree / DURATIONS_PATH).read_text(encoding="utf-8") == before


def test_no_leg_recording_anything_fails_and_keeps_the_file(
    tree: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = (tree / DURATIONS_PATH).read_text(encoding="utf-8")

    assert main(["--root", str(tree), str(tmp_path / "absent.json")]) == 1

    assert "upload broke" in capsys.readouterr().err
    assert (tree / DURATIONS_PATH).read_text(encoding="utf-8") == before


def test_a_root_under_which_no_file_resolves_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fresh = _write(tmp_path / "1.json", {"tests/test_a.py::t": 1.0})

    assert main(["--root", str(tmp_path / "elsewhere"), str(fresh)]) == 2

    assert "the root is wrong" in capsys.readouterr().err


def test_a_corrupt_slice_refuses_the_refresh_and_preserves_the_committed_times(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = (tree / DURATIONS_PATH).read_bytes()
    fresh = _write(tree / "slice.json", {"tests/test_a.py::t": -1.0})

    assert main(["--root", str(tree), str(fresh)]) == 2
    assert "tests/test_a.py::t" in capsys.readouterr().err
    assert (tree / DURATIONS_PATH).read_bytes() == before
