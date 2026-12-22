"""The force-keep layer over the tach pytest plugin.

The layer re-adds our escalations (floor dirs, reference-readers, mirrors, changed tests) over
the plugin's deselection, in the SAME session. Three surfaces are pinned: the item
partition (which collected items are protected), the ``force_keep_for`` chain over real
git under ``tmp_path`` (with its fail-safe), and the collection hook wrapper itself —
driven directly to prove a protected item survives an inner deselection. A fourth runs
the lane's real flag shape, where a re-inserted conformance item must still carry its ceiling.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.quality import force_keep_plugin as plugin
from teatree.quality.affected_tests import (
    FLOOR_DIRS,
    SCENARIO_MARKER,
    SURFACE_KEEP_OPTION,
    SURFACE_SCENARIO_OPTION,
    ForceKeep,
    SelectionReason,
    SurfaceSelection,
)
from teatree.quality.force_keep_plugin import (
    PROTECT_ALL,
    force_keep_for,
    protected_items,
    pytest_collection_modifyitems,
)
from teatree.quality.pytest_resource_contract import nested_pytest_env
from tests._git_repo import make_git_repo, run_git
from tests.teatree_quality.real_pytest_pool_support import REPO


def _item(root: Path, rel: str, scenario: str | None = None) -> SimpleNamespace:
    marker = SimpleNamespace(args=(scenario,)) if scenario else None
    return SimpleNamespace(
        path=root / rel,
        nodeid=rel if scenario is None else f"{rel}[{scenario}]",
        get_closest_marker=lambda name: marker if name == SCENARIO_MARKER else None,
    )


def _config(root: Path) -> SimpleNamespace:
    options = {"--tach-base": "origin/main", "--tach-head": "", SURFACE_KEEP_OPTION: [], SURFACE_SCENARIO_OPTION: []}
    return SimpleNamespace(rootpath=root, getoption=options.__getitem__)


class TestProtectedItems:
    _ROOT = Path("/repo")

    def test_only_force_kept_items_are_protected(self) -> None:
        items = [
            _item(self._ROOT, "tests/quality/test_a.py"),  # under a floor dir
            _item(self._ROOT, "tests/test_blueprint_sync.py"),  # exact force-kept file
            _item(self._ROOT, "tests/teatree_other/test_z.py"),  # neither
        ]
        keep = ForceKeep(paths=("tests/quality", "tests/test_blueprint_sync.py"))
        kept = protected_items(items, self._ROOT, keep)
        assert {i.nodeid for i in kept} == {"tests/quality/test_a.py", "tests/test_blueprint_sync.py"}

    def test_protect_all_keeps_every_item(self) -> None:
        items = [_item(self._ROOT, "tests/a/test_a.py"), _item(self._ROOT, "tests/b/test_b.py")]
        assert protected_items(items, self._ROOT, PROTECT_ALL) == items

    def test_a_replay_file_kept_only_for_reading_a_path_protects_its_selected_scenarios_and_unmarked_items(
        self,
    ) -> None:
        replay = "tests/eval_replay/test_scenarios_anti_vacuous.py"
        items = [_item(self._ROOT, replay, name) for name in ("a", "b", "c")] + [_item(self._ROOT, replay)]
        keep = ForceKeep(
            paths=(replay,),
            reasons=(SelectionReason(test=replay, kind="reference-read", chain=()),),
            scenarios=("a",),
        )

        kept = protected_items(items, self._ROOT, keep)

        assert kept == [items[0], items[3]]

    def test_an_item_outside_the_root_is_not_protected(self) -> None:
        outside = _item(Path("/elsewhere"), "tests/quality/test_a.py")
        kept = protected_items([outside], self._ROOT, ForceKeep(paths=("tests/quality",)))
        assert kept == []


class TestForceKeepForOverRealGit:
    def test_a_changed_test_file_is_force_kept(self, tmp_path: Path) -> None:
        make_git_repo(tmp_path)
        # The test environment writes its isolated data directory into the repo root at runtime; keep it
        # untracked-invisible so it does not read as a diff and escalate the verdict.
        (tmp_path / ".gitignore").write_text("isolated-data/\n")
        run_git(tmp_path, "add", ".gitignore")
        run_git(tmp_path, "commit", "-qm", "ignore runtime droppings")
        run_git(tmp_path, "checkout", "-q", "-b", "work")
        (tmp_path / "tests/teatree_work").mkdir(parents=True)
        (tmp_path / "tests/teatree_work/test_thing.py").write_text("def test_x() -> None: ...\n")
        run_git(tmp_path, "add", "-A")
        run_git(tmp_path, "commit", "-qm", "add test")

        keep = force_keep_for(tmp_path, "main", SurfaceSelection())
        assert keep is not PROTECT_ALL
        assert set(FLOOR_DIRS) <= set(keep.paths)
        assert "tests/teatree_work/test_thing.py" in keep.paths

    def test_a_full_verdict_protects_every_item(self, tmp_path: Path) -> None:
        make_git_repo(tmp_path)
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests/conftest.py").write_text("# base\n")
        run_git(tmp_path, "add", "-A")
        run_git(tmp_path, "commit", "-qm", "base")
        run_git(tmp_path, "checkout", "-q", "-b", "work")
        (tmp_path / "tests/conftest.py").write_text("# changed tree-wide\n")
        run_git(tmp_path, "add", "-A")
        run_git(tmp_path, "commit", "-qm", "conftest")

        assert force_keep_for(tmp_path, "main", SurfaceSelection()) is PROTECT_ALL

    def test_a_head_commit_leaves_the_run_s_own_files_out_of_the_diff(self, tmp_path: Path) -> None:
        make_git_repo(tmp_path)
        (tmp_path / "tests/teatree_work").mkdir(parents=True)
        (tmp_path / "tests/teatree_work/test_thing.py").write_text("# base\n")
        run_git(tmp_path, "add", "-A")
        run_git(tmp_path, "commit", "-qm", "base")
        run_git(tmp_path, "checkout", "-q", "-b", "work")
        (tmp_path / "tests/teatree_work/test_thing.py").write_text("# changed\n")
        run_git(tmp_path, "commit", "-qam", "test")
        (tmp_path / "report-core-1.xml").write_text("<testsuites/>\n")

        assert force_keep_for(tmp_path, "main", SurfaceSelection()) is PROTECT_ALL
        keep = force_keep_for(tmp_path, "main", SurfaceSelection(), "HEAD")
        assert "tests/teatree_work/test_thing.py" in keep.paths

    def test_a_non_git_dir_fails_safe_to_protect_all(self, tmp_path: Path) -> None:
        assert force_keep_for(tmp_path, "origin/main", SurfaceSelection()) is PROTECT_ALL


class TestResolveBase:
    def test_reads_the_tach_base_option(self) -> None:
        config = SimpleNamespace(getoption=lambda _name: "origin/dev")
        assert plugin._resolve_base(config) == "origin/dev"

    def test_falls_back_to_default_when_absent(self) -> None:
        def _missing(_name: str) -> str:
            raise ValueError

        assert plugin._resolve_base(SimpleNamespace(getoption=_missing)) == "origin/main"

    def test_falls_back_to_default_when_empty(self) -> None:
        assert plugin._resolve_base(SimpleNamespace(getoption=lambda _name: None)) == "origin/main"


class TestCollectionHookWrapperForceKeeps:
    """The wrapper must survive an inner deselection of a protected item (single session)."""

    def _drive(self, items: list[SimpleNamespace], deselect: object, config: SimpleNamespace) -> None:
        gen = pytest_collection_modifyitems(config, items)
        next(gen)  # advance to the yield — protected items are now hidden from inner hooks
        items[:] = [i for i in items if i is not deselect]  # simulate the tach plugin deselecting
        with pytest.raises(StopIteration):
            gen.send(None)  # resume — the finally re-inserts the protected items

    def test_a_protected_item_the_inner_hook_dropped_is_re_added(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        protected = _item(tmp_path, "tests/quality/test_floor.py")
        unrelated = _item(tmp_path, "tests/teatree_other/test_z.py")
        items = [protected, unrelated]
        monkeypatch.setattr(
            plugin, "force_keep_for", lambda _root, _base, _surface, _head: ForceKeep(paths=("tests/quality",))
        )
        config = _config(tmp_path)

        # The inner hook (tach) tries to drop the protected floor-dir item.
        self._drive(items, deselect=protected, config=config)

        nodeids = {i.nodeid for i in items}
        assert "tests/quality/test_floor.py" in nodeids  # force-kept despite the inner drop
        assert "tests/teatree_other/test_z.py" in nodeids  # inner-kept item stays

    def test_an_inner_drop_of_an_unprotected_item_is_honoured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        protected = _item(tmp_path, "tests/quality/test_floor.py")
        unrelated = _item(tmp_path, "tests/teatree_other/test_z.py")
        items = [protected, unrelated]
        monkeypatch.setattr(
            plugin, "force_keep_for", lambda _root, _base, _surface, _head: ForceKeep(paths=("tests/quality",))
        )
        config = _config(tmp_path)

        # The inner hook drops the UNPROTECTED item — it must stay dropped.
        self._drive(items, deselect=unrelated, config=config)

        nodeids = {i.nodeid for i in items}
        assert "tests/teatree_other/test_z.py" not in nodeids
        assert "tests/quality/test_floor.py" in nodeids


class TestTheSurfaceOptionsNarrowAReplayFileOnARealPytestLine:
    _REPLAY = """\
import pytest

SKILL = "skills/zz/SKILL.md"


@pytest.mark.parametrize(
    "name", [pytest.param(name, marks=pytest.mark.eval_scenario(name)) for name in ("a", "b", "c")]
)
def test_replay(name: str) -> None: ...


def test_unmarked() -> None: ...
"""

    _DESELECT_EVERYTHING_IT_SEES = """\
def pytest_collection_modifyitems(config, items):
    config.hook.pytest_deselected(items=list(items))
    items[:] = []
"""

    def _passed(self, tmp_path: Path, *surface_options: str) -> set[str]:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "skills/zz").mkdir(parents=True)
        (repo / "skills/zz/SKILL.md").write_text("base\n")
        (repo / "tests").mkdir()
        (repo / "tests/test_replay.py").write_text(self._REPLAY)
        (repo / "tests/conftest.py").write_text(self._DESELECT_EVERYTHING_IT_SEES)
        (repo / "pytest.ini").write_text("[pytest]\nmarkers =\n    eval_scenario(name): a scenario replay\n")
        (repo / ".gitignore").write_text("__pycache__/\n")
        make_git_repo(repo)
        run_git(repo, "add", "-A")
        run_git(repo, "commit", "-qm", "base")
        run_git(repo, "checkout", "-q", "-b", "work")
        (repo / "skills/zz/SKILL.md").write_text("changed\n")
        run_git(repo, "commit", "-qam", "edit the skill")
        env = nested_pytest_env(PYTHONPATH=os.pathsep.join(filter(None, [str(REPO), os.environ.get("PYTHONPATH")])))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-n",
                "0",
                "--no-cov",
                "-p",
                "no:cacheprovider",
                "--tach",
                "--tach-base",
                "main",
                "-p",
                "teatree.quality.force_keep_plugin",
                *surface_options,
                "-v",
                "--color=no",
                "tests/test_replay.py",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=100,
            check=False,
        )
        assert result.returncode in {0, 5}, result.stdout + result.stderr
        return {line.split(" ")[0].split("::", 1)[1] for line in result.stdout.splitlines() if " PASSED" in line}

    @pytest.mark.timeout(120)
    def test_only_the_selected_scenarios_and_the_unmarked_items_run(self, tmp_path: Path) -> None:
        passed = self._passed(tmp_path, f"{SURFACE_SCENARIO_OPTION}=a", f"{SURFACE_SCENARIO_OPTION}=c")

        assert passed == {"test_replay[a]", "test_replay[c]", "test_unmarked"}

    @pytest.mark.timeout(120)
    def test_with_no_scenario_selected_no_marked_item_runs(self, tmp_path: Path) -> None:
        assert self._passed(tmp_path) == {"test_unmarked"}

    @pytest.mark.timeout(120)
    def test_a_kept_replay_file_runs_whole_with_no_scenario_selected(self, tmp_path: Path) -> None:
        passed = self._passed(tmp_path, f"{SURFACE_KEEP_OPTION}=tests/test_replay.py")

        assert passed == {"test_replay[a]", "test_replay[b]", "test_replay[c]", "test_unmarked"}


class TestAReInsertedConformanceItemKeepsTheLaneCeiling:
    @pytest.mark.timeout(120)
    def test_the_lane_flag_shape_runs_the_ceiling_assertion_green(self, tmp_path: Path) -> None:
        # A committed throwaway repo: the diff against HEAD is zero whatever the ambient checkout holds
        # (CI writes untracked coverage files into it, and any untracked path reads FULL and keeps nothing).
        conformance = tmp_path / "tests/conformance"
        conformance.mkdir(parents=True)
        for name in ("conftest.py", "test_lane_ceiling.py"):
            shutil.copy(REPO / "tests/conformance" / name, conformance / name)
        (tmp_path / "pytest.ini").write_text("[pytest]\n")
        (tmp_path / ".gitignore").write_text("__pycache__/\n")
        make_git_repo(tmp_path)
        run_git(tmp_path, "add", "-A")
        run_git(tmp_path, "commit", "-qm", "lane ceiling probe")
        env = nested_pytest_env(PYTHONPATH=os.pathsep.join(filter(None, [str(REPO), os.environ.get("PYTHONPATH")])))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-n",
                "0",
                "--no-cov",
                "-p",
                "no:cacheprovider",
                "--tach",
                "--tach-base",
                "HEAD",
                "-p",
                "teatree.quality.force_keep_plugin",
                "-q",
                "tests/conformance/test_lane_ceiling.py::TestTheCeilingIsLiveOnThisLane",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=100,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 passed" in result.stdout, result.stdout
