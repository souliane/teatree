"""``check_surface_map.py`` gates a merge request's behaviour changes on the committed surface map."""

import importlib.util
from pathlib import Path

import pytest

from teatree.eval.discovery import discover_core_specs
from teatree.eval.surface_map import recorded_streams
from tests._git_repo import make_git_repo, merge_base_with_origin_main, run_git

_SPEC = importlib.util.spec_from_file_location(
    "check_surface_map", Path(__file__).parents[2] / "scripts" / "eval" / "check_surface_map.py"
)
assert _SPEC is not None
assert _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
main = _MODULE.main

_NEW_SKILL = "skills/zz-new/SKILL.md"
_GRADER = "src/teatree/eval/zz_grader.py"


def _map_text(*, uncovered: tuple[str, ...] = (), mapped: str = "[]") -> str:
    return (
        "behaviour: ['skills/**/*.md']\n"
        "graders: ['src/teatree/eval/**/*.py']\n"
        f"mapped: {mapped}\n"
        f"uncovered: {list(uncovered)}\n"
    )


def _commit(repo: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        if text is None:
            (repo / name).unlink()
            continue
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "step")


def _repo(tmp_path: Path, map_text: str | None, *skills: str) -> Path:
    repo = make_git_repo(tmp_path / "repo")
    files: dict[str, str | None] = dict.fromkeys((*skills, _GRADER, "docs/a.md"), "x\n")
    _commit(repo, files | ({"evals/surface_map.yaml": map_text} if map_text is not None else {}))
    return repo


def _check(repo: Path, *extra: str) -> int:
    return main(["check", "--repo-root", str(repo), "--base-ref", "HEAD", *extra])


class TestCheck:
    def test_a_map_listing_every_behaviour_path_passes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo(tmp_path, _map_text(uncovered=(_NEW_SKILL,)), _NEW_SKILL)

        assert _check(repo) == 0
        assert capsys.readouterr().out == ""

    def test_a_behaviour_path_with_no_entry_fails_naming_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo(tmp_path, _map_text(), _NEW_SKILL)

        assert _check(repo) == 1
        output = capsys.readouterr()
        assert _NEW_SKILL in output.err
        assert output.out == ""

    def test_a_path_mapped_to_a_scenario_with_recorded_streams_passes(self, tmp_path: Path) -> None:
        name = next(spec.name for spec in discover_core_specs() if recorded_streams(spec))
        mapped = f"[{{paths: ['skills/zz-new/*.md'], scenarios: [{name}]}}]"

        assert _check(_repo(tmp_path, _map_text(mapped=mapped), _NEW_SKILL)) == 0

    @pytest.mark.parametrize("map_text", [None, "not: a map\n"], ids=["absent", "invalid"])
    def test_an_unreadable_map_exits_2(self, tmp_path: Path, map_text: str | None) -> None:
        assert _check(_repo(tmp_path, map_text, _NEW_SKILL)) == 2

    def test_a_new_uncovered_path_beside_a_base_without_it_fails(self, tmp_path: Path) -> None:
        old, new = "skills/zz-old/SKILL.md", "skills/zz-new/SKILL.md"
        repo = _repo(tmp_path, _map_text(uncovered=(old,)), old)

        _commit(repo, {new: "x\n", "evals/surface_map.yaml": _map_text(uncovered=(old, new))})

        assert _check(repo, "--base-ref", "HEAD~1") == 1

    def test_renaming_an_uncovered_path_keeps_the_list_the_same_size(self, tmp_path: Path) -> None:
        old, new = "skills/zz-old/SKILL.md", "skills/zz-new/SKILL.md"
        repo = _repo(tmp_path, _map_text(uncovered=(old,)), old)

        _commit(repo, {old: None, new: "x\n", "evals/surface_map.yaml": _map_text(uncovered=(new,))})

        assert _check(repo, "--base-ref", "HEAD~1") == 0

    def test_the_map_that_first_lands_has_no_base_to_shrink_from(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _repo(tmp_path, None, _NEW_SKILL)
        _commit(repo, {"evals/surface_map.yaml": _map_text(uncovered=(_NEW_SKILL,))})

        assert _check(repo, "--base-ref", "HEAD~1") == 0
        assert "no surface map at HEAD~1" in capsys.readouterr().err

    def test_an_unreadable_base_ref_exits_2(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, _map_text(uncovered=(_NEW_SKILL,)), _NEW_SKILL)

        assert _check(repo, "--base-ref", "no-such-ref") == 2


class TestTheBaseTheUncoveredListMayNotOutgrow:
    def _grown_repo(self, tmp_path: Path) -> Path:
        old, new = "skills/zz-old/SKILL.md", "skills/zz-new/SKILL.md"
        repo = _repo(tmp_path, _map_text(uncovered=(old,)), old)
        _commit(repo, {new: "x\n", "evals/surface_map.yaml": _map_text(uncovered=(old, new))})
        return repo

    def test_a_merge_request_pipeline_uses_the_diff_base_it_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._grown_repo(tmp_path)
        monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", run_git(repo, "rev-parse", "HEAD~1"))

        assert main(["check", "--repo-root", str(repo)]) == 1

    def test_without_one_the_base_is_the_merge_base_with_origin_main(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._grown_repo(tmp_path)
        monkeypatch.delenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", raising=False)
        run_git(repo, "update-ref", "refs/remotes/origin/main", run_git(repo, "rev-parse", "HEAD~1"))

        assert main(["check", "--repo-root", str(repo)]) == 1

    def test_a_base_that_cannot_be_resolved_exits_2(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = self._grown_repo(tmp_path)
        monkeypatch.delenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", raising=False)

        assert main(["check", "--repo-root", str(repo)]) == 2


def test_the_committed_map_accounts_for_every_behaviour_path_of_the_tree(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A clone with no origin/main (local, or a shallow CI checkout) compares with HEAD's own map: every behaviour path
    # is still checked, and only the uncovered list's growth has no older base.
    base = merge_base_with_origin_main(str(_MODULE.REPO_ROOT)) or "HEAD"

    assert main(["check", "--base-ref", base]) == 0, capsys.readouterr().err
