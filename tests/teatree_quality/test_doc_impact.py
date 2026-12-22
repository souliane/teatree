"""Documentation-impact classification.

The binding invariant: a docs-only path is proven to have NO executable semantics,
so it must not escalate the selection to the whole tree — but every test that
genuinely READS the changed doc must still be selected. Under-selecting a
doc-consistency test is the failure this module must never produce.
"""

import os
from pathlib import Path

import pytest

from teatree.quality.doc_impact import disk_reference_reader_lookup, is_doc_path, reference_tokens


class TestIsDocPath:
    @pytest.mark.parametrize(
        "path",
        [
            "BLUEPRINT.md",
            "README.md",
            "docs/blueprint/appendix.md",
            "docs/generated/antipattern-catalog.md",
            "docs/dashboard.png",
            "skills/rules/SKILL.md",
        ],
    )
    def test_documentation_paths_are_doc_paths(self, path: str) -> None:
        assert is_doc_path(path)

    @pytest.mark.parametrize(
        "path",
        [
            "src/teatree/quality/affected_tests.py",
            "src/teatree/quality/antipatterns.yaml",
            "src/teatree/core/README.md",
            "tests/fixtures/corpus.md",
            "tests/conftest.py",
            "docs/conf.py",
            "pyproject.toml",
            "dev/test-shuffle.sh",
            "scripts/ci/changed_lanes.py",
        ],
    )
    def test_executable_or_in_root_paths_are_not_doc_paths(self, path: str) -> None:
        assert not is_doc_path(path)


class TestReferenceTokens:
    def test_root_doc_yields_its_own_name(self) -> None:
        assert reference_tokens(["BLUEPRINT.md"]) == frozenset({"BLUEPRINT.md"})

    def test_nested_doc_yields_path_basename_and_every_directory_prefix(self) -> None:
        assert reference_tokens(["docs/generated/catalog.md"]) == frozenset(
            {"docs/generated/catalog.md", "catalog.md", "docs/generated/", "docs/"}
        )

    def test_a_python_file_also_yields_the_name_a_test_imports_it_by(self) -> None:
        assert reference_tokens(["scripts/ci/assign_shards.py"]) == frozenset(
            {"scripts/ci/assign_shards.py", "assign_shards.py", "assign_shards", "scripts/ci/", "scripts/"}
        )

    def test_tokens_union_across_several_docs(self) -> None:
        tokens = reference_tokens(["BLUEPRINT.md", "skills/rules/SKILL.md"])
        assert {"BLUEPRINT.md", "SKILL.md", "skills/", "skills/rules/"} <= tokens


class TestDiskReferenceReaderLookup:
    def _tree(self, root: Path) -> None:
        (root / "tests" / "teatree_quality").mkdir(parents=True)
        (root / "tests" / "teatree_quality" / "test_blueprint_sync.py").write_text(
            'BLUEPRINT = Path(__file__).parents[2] / "BLUEPRINT.md"\n', encoding="utf-8"
        )
        (root / "tests" / "teatree_quality" / "test_unrelated.py").write_text("assert True\n", encoding="utf-8")

    def test_selects_the_test_that_names_the_changed_doc(self, tmp_path: Path) -> None:
        self._tree(tmp_path)
        lookup = disk_reference_reader_lookup(tmp_path)
        assert lookup(reference_tokens(["BLUEPRINT.md"])) == ("tests/teatree_quality/test_blueprint_sync.py",)

    def test_leaves_out_a_test_that_never_names_the_doc(self, tmp_path: Path) -> None:
        self._tree(tmp_path)
        lookup = disk_reference_reader_lookup(tmp_path)
        assert "tests/teatree_quality/test_unrelated.py" not in lookup(reference_tokens(["BLUEPRINT.md"]))

    def test_no_changed_doc_selects_nothing(self, tmp_path: Path) -> None:
        self._tree(tmp_path)
        assert disk_reference_reader_lookup(tmp_path)(frozenset()) == ()

    def test_an_unreadable_helper_refuses_the_incomplete_selection(self, tmp_path: Path) -> None:
        self._tree(tmp_path)
        helper = tmp_path / "tests" / "helper.py"
        helper.symlink_to(tmp_path / "missing-helper")
        with pytest.raises(OSError, match=r"helper\.py"):
            disk_reference_reader_lookup(tmp_path)(reference_tokens(["BLUEPRINT.md"]))

    def test_a_missing_test_root_refuses_the_incomplete_selection(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="tests"):
            disk_reference_reader_lookup(tmp_path)(reference_tokens(["BLUEPRINT.md"]))

    def test_an_unreadable_subdirectory_refuses_the_incomplete_selection(self, tmp_path: Path) -> None:
        unreadable = tmp_path / "tests" / "unreadable"
        unreadable.mkdir(parents=True)
        unreadable.chmod(0)
        try:
            if os.access(unreadable, os.R_OK):
                pytest.skip("directory permissions do not restrict this test process")
            with pytest.raises(PermissionError, match="unreadable"):
                disk_reference_reader_lookup(tmp_path)(reference_tokens(["BLUEPRINT.md"]))
        finally:
            unreadable.chmod(0o700)


class TestADataFolderChangeSelectsTheTestsThatReadTheFolder:
    _READERS = {
        "tests/teatree_skills/test_walks_the_folder.py": (
            'SKILLS = Path(__file__).parents[2] / "skills"\nfor found in SKILLS.rglob("SKILL.md"):\n    pass\n'
        ),
        "tests/teatree_eval/test_globs_the_folder.py": 'for found in ROOT.glob("evals/scenarios/*.yaml"):\n    pass\n',
        "tests/teatree_other/test_reads_nothing_on_disk.py": "assert True\n",
    }

    def _tree(self, root: Path) -> None:
        for relative, source in self._READERS.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(source, encoding="utf-8")

    def test_a_file_changed_inside_a_walked_folder_selects_the_walker(self, tmp_path: Path) -> None:
        self._tree(tmp_path)

        selected = disk_reference_reader_lookup(tmp_path)(reference_tokens(["skills/code/references/guard.md"]))

        assert selected == ("tests/teatree_skills/test_walks_the_folder.py",)

    def test_a_file_matched_by_a_globbed_pattern_selects_the_globbing_test(self, tmp_path: Path) -> None:
        self._tree(tmp_path)

        selected = disk_reference_reader_lookup(tmp_path)(reference_tokens(["evals/scenarios/interactive.yaml"]))

        assert selected == ("tests/teatree_eval/test_globs_the_folder.py",)


class TestRealRepoReadersAreMapped:
    """The mapping is not vacuous, on the real tree, for both classes it serves.

    This repo HAS doc-consistency tests, and it HAS tests that assert on the ``dev/``
    lane runners — an edit to either must still select them.
    """

    _ROOT = Path(__file__).resolve().parents[2]

    def test_blueprint_edit_selects_the_real_blueprint_tests(self) -> None:
        selected = disk_reference_reader_lookup(self._ROOT)(reference_tokens(["BLUEPRINT.md"]))
        assert "tests/test_blueprint_readme_pr_sync.py" in selected
        assert "tests/test_check_blueprint_sync_hook.py" in selected

    def test_lane_runner_edit_selects_the_real_tests_that_assert_on_it(self) -> None:
        selected = disk_reference_reader_lookup(self._ROOT)(reference_tokens(["dev/test-shuffle.sh"]))
        assert "tests/test_lane_verdict_visibility.py" in selected
        assert "tests/test_ci_shuffle_lane_scope.py" in selected
