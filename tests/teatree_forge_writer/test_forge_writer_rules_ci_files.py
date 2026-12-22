"""The files the main CI file includes on the default branch, and the path the project's pipeline is read from."""

import pytest

from teatree.forge_writer.rules import ci_files, pipeline_files
from tests._ruled_repos_kit import CI_FILES, SCENE_RULED_CI_FILES

PROJECTS = sorted(CI_FILES)


class TestTheClosureOnTheDefaultBranch:
    @pytest.mark.parametrize("project", PROJECTS)
    def test_the_closure_of_the_main_ci_file_is_exactly_the_protected_row(self, project: str) -> None:
        closure = pipeline_files.include_closure(CI_FILES[project].get)

        assert closure.refusal == ""
        assert set(closure.files) == SCENE_RULED_CI_FILES[project]

    @pytest.mark.parametrize("project", PROJECTS)
    def test_a_file_the_main_ci_file_starts_to_include_is_outside_the_row(self, project: str) -> None:
        reader = {**CI_FILES[project], ".gitlab-ci.yml": "include:\n  - local: '.ci-new.yml'\n", ".ci-new.yml": ""}

        closure = pipeline_files.include_closure(reader.get)

        assert ci_files.outside_the_table(project, closure.files) == [".ci-new.yml"]

    def test_a_wildcard_local_include_fails_the_closure(self) -> None:
        files = {".gitlab-ci.yml": "include:\n  - local: 'ci/*.yml'\n"}

        closure = pipeline_files.include_closure(files.get)

        assert "wildcard" in closure.refusal

    def test_a_file_the_default_branch_does_not_hold_fails_the_closure(self) -> None:
        files = {".gitlab-ci.yml": "include:\n  - local: 'gone.yml'\n"}

        closure = pipeline_files.include_closure(files.get)

        assert "gone.yml cannot be read" in closure.refusal

    @pytest.mark.parametrize(
        "stanza",
        [
            "include: [a.yml]",
            "include:\n  - local: &anchor a.yml",
            "include:\n  - local: a.yml\n    surprise: 1",
            "include:\n  - !reference [x, y]",
            "include:\n  - local:\n      a.yml",
            '"include":\n  - local: .ci-new.yml',
            "'include':\n  - local: .ci-new.yml",
            "  include:\n    - local: .ci-new.yml",
            "{include: [{local: .ci-new.yml}]}",
            "? include\n: [.ci-new.yml]",
            "<<: *shared",
        ],
    )
    def test_an_include_form_the_rules_cannot_read_fails_the_closure(self, stanza: str) -> None:
        closure = pipeline_files.include_closure({".gitlab-ci.yml": f"{stanza}\n"}.get)

        assert "has a form the rules cannot read" in closure.refusal


class TestTheIncludeSectionsOfOneFile:
    def test_every_include_key_of_a_file_counts(self) -> None:
        text = "include:\n  - a.yml\nstages: [x]\ninclude:\n  - b.yml\n"

        assert ci_files.local_includes(text) == ["a.yml", "b.yml"]

    def test_only_files_of_the_repository_are_local_includes(self) -> None:
        text = (
            "include:\n"
            "  - project: 'group/shared'\n    file:\n      - 'x.yml'\n"
            "  - template: 'SAST.gitlab-ci.yml'\n"
            "  - remote: 'https://example.test/x.yml'\n"
            "  - https://example.test/y.yml\n"
            "  - local: '/e2e/build.yaml'\n    rules:\n      - if: $TAG\n"
        )

        assert ci_files.local_includes(text) == ["/e2e/build.yaml"]


class TestTheConfigurationPath:
    @pytest.mark.parametrize("value", [None, ""])
    def test_an_unset_path_is_the_default(self, value: str | None) -> None:
        assert ci_files.ci_path_refusal(value) == ""

    @pytest.mark.parametrize("value", [".gitlab/ci.yml", "ci.yml@group/other", " ", False, 0])
    def test_any_other_value_is_not(self, value: object) -> None:
        assert "not the default" in ci_files.ci_path_refusal(value)
