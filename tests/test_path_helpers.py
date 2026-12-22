"""Tests for ``teatree.path_helpers``."""

import re
from pathlib import Path

import pytest

from teatree import paths
from teatree.generation import GENERATION_ENV
from teatree.path_helpers import PathHelpers
from teatree.paths import GENERATION_MARKER


class TestCoreRepoRoot:
    """The core checkout the dream destination classifier probes against."""

    def test_core_repo_root_resolves_the_running_editable_checkout(self) -> None:
        # Deliberately non-hermetic: a None here means every core-fix destination
        # would silently fall back to the prefix predicate in CI.
        assert PathHelpers.core_repo_root() == paths.teatree_source_root()

    def test_a_tree_without_both_markers_is_not_a_core_checkout(self, tmp_path: Path) -> None:
        (tmp_path / "src" / "teatree").mkdir(parents=True)
        (tmp_path / "src" / "teatree" / "__init__.py").touch()

        assert PathHelpers.core_repo_root(root=tmp_path) is None

    def test_a_tree_with_both_markers_is_a_core_checkout(self, tmp_path: Path) -> None:
        (tmp_path / "src" / "teatree").mkdir(parents=True)
        (tmp_path / "src" / "teatree" / "__init__.py").touch()
        (tmp_path / "pyproject.toml").touch()

        assert PathHelpers.core_repo_root(root=tmp_path) == tmp_path


class TestBakedGeneration:
    def test_the_stamp_of_the_running_generation_is_the_one_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / GENERATION_MARKER).write_text("c" * 40 + "\n", encoding="utf-8")

        monkeypatch.setenv(GENERATION_ENV, "c" * 40)
        assert PathHelpers.baked_generation(tmp_path) == "c" * 40
        assert PathHelpers.is_baked_generation_root(tmp_path) is True

        monkeypatch.setenv(GENERATION_ENV, "d" * 40)
        assert PathHelpers.baked_generation(tmp_path) == ""
        assert PathHelpers.is_baked_generation_root(tmp_path) is False

    def test_an_unstamped_tree_has_no_generation(self, tmp_path: Path) -> None:
        assert PathHelpers.baked_generation(tmp_path) == ""

    def test_the_marker_is_read_only_by_the_path_modules(self) -> None:
        source = paths.teatree_source_root() / "src" / "teatree"
        readers = {
            module.relative_to(source).as_posix()
            for module in source.rglob("*.py")
            if re.search(r"GENERATION_MARKER\)\s*\.read_text", module.read_text(encoding="utf-8"))
        }
        assert readers == {"paths.py", "path_helpers.py"}


def test_generation_membership_requires_a_matching_sealed_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "image"
    nested = root / "src" / "teatree"
    nested.mkdir(parents=True)
    (root / GENERATION_MARKER).write_text("c" * 40 + "\n")
    monkeypatch.setenv(GENERATION_ENV, "c" * 40)
    assert PathHelpers.within_baked_generation(nested)
    assert not PathHelpers.within_baked_generation(tmp_path / "unsealed")
    monkeypatch.setenv(GENERATION_ENV, "d" * 40)
    assert not PathHelpers.within_baked_generation(nested)


def test_the_canonical_handoff_home_is_not_redirected_by_a_process_data_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical = PathHelpers.true_canonical_data_dir()
    isolated = tmp_path / "isolated-process-data"
    monkeypatch.setenv("T3_DATA_DIR", str(isolated))
    assert paths.data_dir_root() == isolated
    assert PathHelpers.true_canonical_data_dir() == canonical
