# test-path: cross-cutting
"""The CI shard assignment must hand every test file to exactly one shard.

``scripts/ci/assign_shards.py`` replaces pytest-split's per-test slicing with a per-file
assignment computed BEFORE collection, so a shard imports only its own files. The
combiner's partition proof leans on it: a file in two shards double-counts its coverage and
a file in none never runs, and either hides behind a green number unless the assignment is
an exact, deterministic partition. These tests drive the CLI entry point from inside a
throwaway repo root, as CI does, and once from the real root against the committed durations.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

from scripts.ci.assign_shards import ShardAssignment, main
from teatree.quality.durations_file import DURATIONS_PATH, read_durations

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    durations: dict[str, float],
    *,
    extra: tuple[str, ...] = (),
) -> None:
    for rel in (*{key.partition("::")[0] for key in durations}, *extra):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "durations.json").write_text(json.dumps(durations), encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def _group(
    group: int, splits: int, capsys: pytest.CaptureFixture[str], *, durations: str = "durations.json"
) -> list[str]:
    capsys.readouterr()
    code = main(["--durations", durations, "--splits", str(splits), "--group", str(group)])
    assert code == 0
    return capsys.readouterr().out.split()


def _all_groups(splits: int, capsys: pytest.CaptureFixture[str]) -> list[list[str]]:
    return [_group(group, splits, capsys) for group in range(1, splits + 1)]


class TestASelectionDealsOnlyItsFiles:
    def test_the_groups_partition_the_selected_files_alone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _repo(tmp_path, monkeypatch, {f"tests/test_{i}.py::t": float(i + 1) for i in range(6)})
        (tmp_path / "selected.txt").write_text("tests/test_1.py\ntests/test_4.py\n", encoding="utf-8")
        placed = []
        for group in (1, 2):
            capsys.readouterr()
            argv = ["--durations", "durations.json", "--only", "selected.txt", "--splits", "2", "--group", str(group)]
            assert main(argv) == 0
            placed.extend(capsys.readouterr().out.split())
        assert sorted(placed) == ["tests/test_1.py", "tests/test_4.py"]


class TestEveryFileLandsInExactlyOneShard:
    def test_the_groups_partition_the_tree(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _repo(tmp_path, monkeypatch, {f"tests/pkg/test_{i}.py::test_x": float(i + 1) for i in range(10)})
        placed = [path for group in _all_groups(3, capsys) for path in group]
        assert Counter(placed) == Counter(f"tests/pkg/test_{i}.py" for i in range(10))

    def test_the_groups_do_not_depend_on_the_order_the_disk_walk_found_the_files(self) -> None:
        files = [f"tests/test_{i}.py" for i in range(9)]
        durations = {f"{path}::t": 1.0 for path in files}
        assert ShardAssignment.build(files, durations, 4) == ShardAssignment.build(reversed(files), durations, 4)

    def test_a_helper_module_is_assigned_like_a_test(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        extra = ("tests/_helper.py", "tests/pkg/__init__.py")
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0}, extra=extra)
        placed = {Path(path).name for group in _all_groups(2, capsys) for path in group}
        assert placed == {"test_a.py", "_helper.py", "__init__.py"}

    def test_a_conftest_is_never_named_on_the_command_line(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        extra = ("tests/conftest.py", "tests/pkg/conftest.py", "tests/pkg/other/conftest.py")
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0}, extra=extra)
        placed = [path for group in _all_groups(1, capsys) for path in group]
        assert placed == ["tests/test_a.py"]

    def test_compiled_caches_are_not_assigned(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0}, extra=("tests/__pycache__/test_a.py",))
        placed = [path for group in _all_groups(1, capsys) for path in group]
        assert placed == ["tests/test_a.py"]


class TestShardsAreBalancedByRecordedDuration:
    def test_no_shard_exceeds_the_ideal_by_more_than_the_largest_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        weights = {f"tests/test_{i}.py": float((i * 7) % 23 + 1) for i in range(40)}
        _repo(tmp_path, monkeypatch, {f"{path}::t": weight for path, weight in weights.items()})
        loads = [sum(weights[path] for path in group) for group in _all_groups(5, capsys)]
        assert max(loads) <= sum(weights.values()) / 5 + max(weights.values())

    def test_a_file_with_no_recorded_duration_weighs_the_mean_recorded_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        extra = ("tests/test_new_a.py", "tests/test_new_b.py")
        _repo(tmp_path, monkeypatch, {f"tests/test_{i}.py::t": 10.0 for i in range(4)}, extra=extra)
        assert sorted(len(group) for group in _all_groups(2, capsys)) == [3, 3]

    def test_a_file_with_no_recorded_duration_is_not_pulled_down_to_the_median(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        durations = {"tests/test_a.py::t": 100.0} | {f"tests/test_{name}.py::t": 1.0 for name in "bcd"}
        _repo(tmp_path, monkeypatch, durations, extra=("tests/test_new.py",))
        groups = _all_groups(3, capsys)
        assert ["tests/test_new.py"] in groups

    def test_an_unrecorded_module_that_holds_no_test_weighs_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        durations = {"tests/test_a.py::t": 10.0} | {f"tests/test_{name}.py::t": 4.0 for name in "bc"}
        _repo(tmp_path, monkeypatch, durations, extra=("tests/_helper.py",))
        assert ["tests/test_a.py"] in _all_groups(2, capsys)

    def test_a_recorded_file_outside_the_dealt_tree_does_not_weigh_the_median(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        durations = {"tests/test_a.py::t": 40.0} | {f"tests/test_{name}.py::t": 10.0 for name in "bcd"}
        durations |= {f"src/module_{i}.py::module_{i}.f": 1000.0 for i in range(3)}
        _repo(tmp_path, monkeypatch, durations, extra=("tests/test_x.py",))
        assert sorted(_all_groups(2, capsys), key=len) == [
            ["tests/test_a.py"],
            ["tests/test_b.py", "tests/test_c.py", "tests/test_d.py", "tests/test_x.py"],
        ]

    def test_the_durations_of_one_files_tests_add_up(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        durations = {"tests/test_big.py::a": 6.0, "tests/test_big.py::b": 6.0}
        durations |= {f"tests/test_small_{i}.py::t": 5.0 for i in range(3)}
        _repo(tmp_path, monkeypatch, durations)
        by_size = sorted(_all_groups(2, capsys), key=len)
        assert by_size == [["tests/test_big.py"], [f"tests/test_small_{i}.py" for i in range(3)]]


class TestMisuseFailsLoud:
    def test_a_missing_durations_file_is_a_refusal_not_an_equal_split(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0})
        assert main(["--durations", "absent.json", "--splits", "2", "--group", "1"]) == 2
        assert "missing" in capsys.readouterr().err

    def test_default_durations_path_comes_from_the_shared_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo(tmp_path, monkeypatch, {"tests/test_a.py": 1.0})
        home = tmp_path / "alternate.json"
        Path("durations.json").rename(home)
        monkeypatch.setattr("scripts.ci.assign_shards.DURATIONS_PATH", home)
        assert main(["--splits", "1", "--group", "1"]) == 0

    def test_an_empty_durations_file_is_a_refusal(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _repo(tmp_path, monkeypatch, {})
        assert main(["--durations", "durations.json", "--splits", "2", "--group", "1"]) == 2

    @pytest.mark.parametrize("seconds", ['"invalid"', "true", "NaN", "-1"])
    def test_a_corrupt_duration_is_a_usage_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], seconds: str
    ) -> None:
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0})
        (tmp_path / "durations.json").write_text(f'{{"tests/test_a.py::t": {seconds}}}', encoding="utf-8")

        assert main(["--durations", "durations.json", "--splits", "1", "--group", "1"]) == 2
        output = capsys.readouterr()
        assert "durations.json" in output.err
        assert "tests/test_a.py::t" in output.err
        assert not output.out

    def test_a_group_left_with_no_file_is_a_refusal_not_an_empty_argument_list(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0})
        assert main(["--durations", "durations.json", "--splits", "2", "--group", "2"]) == 2

    @pytest.mark.parametrize("group", [0, 3])
    def test_a_group_outside_one_to_splits_is_a_refusal(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        group: int,
    ) -> None:
        _repo(tmp_path, monkeypatch, {"tests/test_a.py::t": 1.0})
        assert main(["--durations", "durations.json", "--splits", "2", "--group", str(group)]) == 2


class TestTheCommittedTree:
    def test_twelve_nonempty_shards_partition_every_file_and_stay_balanced(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(_REPO_ROOT)
        per_file = read_durations(DURATIONS_PATH)
        groups = [_group(group, 12, capsys, durations=DURATIONS_PATH.as_posix()) for group in range(1, 13)]
        sources = (p for p in Path("tests").rglob("*.py") if "__pycache__" not in p.parts)
        on_disk = {p.as_posix() for p in sources if p.name != "conftest.py"}
        placed = [path for group in groups for path in group]
        assert (len(placed), set(placed)) == (len(on_disk), on_disk)
        assert all(groups)
        loads = [sum(per_file.get(path, 0.0) for path in group) for group in groups]
        assert max(loads) <= sum(per_file.values()) / 12 + max(per_file.values())
