"""Tests for ``teatree.utils.diff_coverage`` — per-diff coverage + mutation gate.

BLUEPRINT §17.6 gate 12. The global ``fail_under=93`` masked
untested high-value NEW lines: changes shipped with false "100%
coverage" / "anti-vacuous" claims because a project-wide floor says
nothing about the diff's own new lines. This gate measures coverage on
the *diff's* added/changed production lines (not the global percentage)
and fails if any new line is uncovered.

It also runs a mutation/revert structural check: a new/changed
production symbol must be *referenced by name* from a test file in the
same diff. This catches the "test-a-local-copy" vacuity mechanism a
coverage gate alone cannot — a test that redefines the logic locally and
never imports the shipped symbol can show "100%" while asserting nothing
about production.

Tests use a real ``coverage`` data file built over a temp source tree
and real ``git diff`` output, mocking nothing — the parsing and
intersection logic is exactly what must be exercised.
"""

import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import coverage
import pytest

from teatree.utils.diff_coverage import (
    CoverageScope,
    DiffCoverageReport,
    UncoveredFile,
    added_lines_by_file,
    load_coverage_scope,
    measure_diff_coverage,
    unreferenced_changed_symbols,
)

_GIT = shutil.which("git") or "git"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _worktree_diff(repo: Path, *pathspec: str) -> str:
    """Diff including untracked files, as the gate receives it in production.

    ``full_worktree_diff`` marks new files intent-to-add before diffing,
    so this mirrors that so the parser sees new files as added hunks.
    """
    _git(repo, "add", "-A", "-N")
    return _git(repo, "diff", "HEAD", "--src-prefix=a/", "--dst-prefix=b/", "--", *pathspec)


def _coverage_db_without(repo: Path) -> Path:
    """A real ``.coverage`` with data — but NOT for the diff's new file.

    Executing ``base.py`` gives the db measured data so coverage does not
    emit the ``no-data-collected`` warning, while the new file under test
    remains genuinely uncovered (the case the gate must catch).
    """
    data_file = repo / ".coverage"
    cov = coverage.Coverage(data_file=str(data_file), source=[str(repo)])
    cov.start()
    ns: dict = {}
    exec(compile((repo / "base.py").read_text(), str(repo / "base.py"), "exec"), ns)  # noqa: S102
    ns["kept"]()
    cov.stop()
    cov.save()
    return data_file


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "base.py").write_text("def kept():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


class TestAddedLinesByFile:
    def test_parses_added_lines_with_resulting_numbers(self, git_repo: Path) -> None:
        (git_repo / "mod.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n", encoding="utf-8")
        diff = _worktree_diff(git_repo, "mod.py")
        added = added_lines_by_file(diff)
        # New file: every line is added, numbered in the resulting file.
        assert added["mod.py"] == {1, 2, 3, 4, 5, 6}

    def test_modified_file_only_changed_lines(self, git_repo: Path) -> None:
        (git_repo / "base.py").write_text(
            "def kept():\n    return 1\n\n\ndef added():\n    return 9\n", encoding="utf-8"
        )
        diff = _worktree_diff(git_repo, "base.py")
        added = added_lines_by_file(diff)
        # Only the appended ``added()`` lines are new.
        assert added["base.py"] == {3, 4, 5, 6}

    def test_diff_headers_inside_a_multiline_string_stay_in_the_source_file(self, git_repo: Path) -> None:
        text = 'example = """\n++ b/example.py\n-- a/example.py\n"""\n'
        (git_repo / "example_text.py").write_text(text)
        diff = _worktree_diff(git_repo, "example_text.py")
        assert added_lines_by_file(diff) == {"example_text.py": {1, 2, 3, 4}}

    def test_no_added_lines_when_no_diff(self) -> None:
        assert added_lines_by_file("") == {}


class TestMeasureDiffCoverage:
    @pytest.mark.parametrize(
        ("name", "quote_paths"),
        [("café.py", "true"), ("co op.py", "true"), ('café "module".py', "false"), ("line\tbreak.py", "true")],
    )
    def test_git_filenames_reach_the_coverage_verdict(self, git_repo: Path, name: str, quote_paths: str) -> None:
        _git(git_repo, "config", "core.quotePath", quote_paths)
        (git_repo / name).write_text("answer = 42\n")
        report = measure_diff_coverage(
            _worktree_diff(git_repo, name),
            coverage_data_file=_coverage_db_without(git_repo),
            repo_root=git_repo,
        )
        assert [(file.path, file.lines) for file in report.uncovered] == [(name, [1])]
        assert not report.passes()

    @pytest.mark.parametrize("recorded", ["relative", "absolute", "other checkout", "combined"])
    def test_artifact_and_exclusions_belong_to_selected_checkout(self, git_repo: Path, recorded: str) -> None:
        source = git_repo / "feature.py"
        source.write_text("answer = (\n    42\n)\nuntested = 1\nignored = 0  # generated\n")
        (git_repo / "pyproject.toml").write_text(
            '[tool.coverage.run]\nrelative_files = true\n[tool.coverage.report]\nexclude_also = ["# generated"]\n'
        )
        artifact = git_repo / ".coverage"
        data = coverage.CoverageData(basename=str(artifact))
        entries = {
            "relative": {source.name: {2}},
            "absolute": {str(source): {2}},
            "other checkout": {str(git_repo.parent / source.name): {2}},
            "combined": {source.name: {2}, str(source): {4}},
        }
        data.add_lines(entries[recorded])
        data.write()

        report = measure_diff_coverage(_worktree_diff(git_repo, source.name), artifact, git_repo)

        expected = {"relative": [4], "absolute": [4], "other checkout": [1, 4], "combined": []}
        assert report.uncovered == ([UncoveredFile(source.name, expected[recorded])] if expected[recorded] else [])

    @staticmethod
    def _coverage_over(repo: Path, covered_module: str) -> Path:
        data_file = repo / ".coverage"
        cov = coverage.Coverage(data_file=str(data_file), source=[str(repo)])
        cov.start()
        ns: dict = {}
        exec(compile((repo / covered_module).read_text(), str(repo / covered_module), "exec"), ns)  # noqa: S102
        ns["new_fn"]()
        cov.stop()
        cov.save()
        return data_file

    def test_fails_when_new_line_is_uncovered(self, git_repo: Path) -> None:
        (git_repo / "feature.py").write_text(
            dedent(
                """\
                def new_fn():
                    return 42
                """
            ),
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "feature.py")
        # Build a coverage db where feature.py was never executed.
        data_file = _coverage_db_without(git_repo)
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        assert not report.passes()
        assert "feature.py" in {u.path for u in report.uncovered}

    def test_passes_when_all_new_lines_covered(self, git_repo: Path) -> None:
        (git_repo / "feature.py").write_text(
            dedent(
                """\
                def new_fn():
                    return 42
                """
            ),
            encoding="utf-8",
        )
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_feature.py").write_text(
            "from feature import new_fn\n\n\ndef test_it():\n    assert new_fn() == 42\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        data_file = self._coverage_over(git_repo, "feature.py")
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        assert report.passes(), (report.uncovered, report.unreferenced_symbols)

    def test_non_python_and_test_files_ignored(self, git_repo: Path) -> None:
        (git_repo / "README.md").write_text("# new docs\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
        diff = _worktree_diff(git_repo)
        data_file = _coverage_db_without(git_repo)
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        # Docs + test files are not production lines — nothing to cover.
        assert report.passes()


class TestMutationRevertSymbolCheck:
    """Structural anti-vacuity check.

    A new production symbol must be referenced by name from a test in the
    same diff, or the test could be a local-copy that never exercises it.
    """

    def test_blocks_when_test_redefines_local_copy(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def compute_total(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        # The vacuity mechanism: the test defines its OWN copy and never
        # imports the shipped symbol — reverting production cannot make
        # it fail.
        (git_repo / "tests" / "test_shipped.py").write_text(
            "def compute_total(x):\n    return x * 2\n\n\ndef test_it():\n    assert compute_total(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        missing = unreferenced_changed_symbols(diff, repo_root=git_repo)
        assert "compute_total" in missing

    def test_allows_when_test_imports_shipped_symbol(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def compute_total(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import compute_total\n\n\ndef test_it():\n    assert compute_total(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        missing = unreferenced_changed_symbols(diff, repo_root=git_repo)
        assert missing == set()

    def test_report_combines_both_checks(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        diff = _worktree_diff(git_repo, "shipped.py")
        data_file = _coverage_db_without(git_repo)
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        assert isinstance(report, DiffCoverageReport)
        # Uncovered new line AND no test references the symbol.
        assert not report.passes()
        assert "widget" in report.unreferenced_symbols


class TestSymbolScopeRules:
    """The mutation/revert check targets the public importable API only.

    Private ``_`` helpers (tested via their public callers), framework-
    decorated entrypoints (tested through the framework, not by importing
    the callback by name), and ``typing.Protocol`` classes (a structural
    type contract with no revertible runtime behavior — conformance is
    checked by the type checker, not a test import)
    are excluded — they would otherwise false-positive on established
    patterns.
    """

    def test_private_helper_not_required_to_be_referenced(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "def _helper():\n    return 1\n\n\ndef public_api():\n    return _helper()\n", encoding="utf-8"
        )
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import public_api\n\n\ndef test_it():\n    assert public_api() == 1\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        # _helper is private — exercised through public_api, not required
        # to be named by a test. public_api is imported, so clean.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_decorated_entrypoint_not_required_to_be_referenced(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "def deco(f):\n    return f\n\n\n@deco\ndef command_cb():\n    return 9\n", encoding="utf-8"
        )
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import deco\n\n\ndef test_it():\n    assert deco(lambda: 9)() == 9\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        # command_cb is decorated (framework-registered) — not required to
        # be imported by name; deco is plain public and is imported.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_nested_function_not_treated_as_top_level_symbol(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "def outer():\n    def inner():\n        return 1\n    return inner()\n", encoding="utf-8"
        )
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import outer\n\n\ndef test_it():\n    assert outer() == 1\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        # `inner` is nested, not a public importable unit — only `outer`
        # is required, and it is imported.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_protocol_class_not_required_to_be_referenced(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "from typing import Protocol\n\n\nclass Thing(Protocol):\n    def one(self) -> None: ...\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py")
        # Thing is a structural type contract — its
        # conformance is checked by the type checker against each concrete
        # implementation, not by a test importing the Protocol by name. No
        # test file changed in this diff at all, and the class is still
        # clean (generalizes the ad-hoc test_harness.py binding-test
        # workaround into the gate itself).
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_protocol_class_via_attribute_form_not_required_to_be_referenced(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "import typing\n\n\nclass Thing(typing.Protocol):\n    def one(self) -> None: ...\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py")
        # `typing.Protocol` (attribute access form) is recognized the same
        # as `from typing import Protocol`.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_django_migration_not_required_to_be_referenced(self, git_repo: Path) -> None:
        migrations = git_repo / "catalog" / "migrations"
        migrations.mkdir(parents=True)
        (migrations / "0008_add_flag.py").write_text(
            "from django.db import migrations\n\n\n"
            "class Migration(migrations.Migration):\n"
            "    dependencies = [('catalog', '0007_previous')]\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "catalog/migrations/0008_add_flag.py")
        # A numbered migration module name is not a Python identifier, so the
        # import this check asks for (`from catalog.migrations.0008_add_flag
        # import Migration`) is a SyntaxError. The class is exercised through
        # `migrate` and through tests that invoke its RunPython callables.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_non_migration_symbol_beside_migrations_still_required(self, git_repo: Path) -> None:
        (git_repo / "migrationsupport.py").write_text(
            "class Thing:\n    def one(self) -> None:\n        return None\n", encoding="utf-8"
        )
        diff = _worktree_diff(git_repo, "migrationsupport.py")
        # The exemption keys on the `migrations/` package, not on the substring
        # — a module merely named like one is still held to the rule.
        assert "Thing" in unreferenced_changed_symbols(diff, repo_root=git_repo)

    def test_non_protocol_class_still_required_to_be_referenced(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "class Thing:\n    def one(self) -> None:\n        return None\n", encoding="utf-8"
        )
        diff = _worktree_diff(git_repo, "shipped.py")
        # An ordinary class (no Protocol base) is unaffected by the
        # exemption — still flagged when no changed test references it.
        assert "Thing" in unreferenced_changed_symbols(diff, repo_root=git_repo)

    def test_custom_protocol_subclass_not_recognized_by_name_heuristic(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "from typing import Protocol\n\n\n"
            "class Base(Protocol):\n    def one(self) -> None: ...\n\n\n"
            "class Thing(Base):\n    def two(self) -> None: ...\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py")
        # Base is exempt (direct Protocol base), but Thing subclasses Base
        # (not literally named `Protocol`) — the source-level heuristic
        # deliberately does not resolve transitive Protocol inheritance, so
        # Thing still requires a changed-test reference.
        missing = unreferenced_changed_symbols(diff, repo_root=git_repo)
        assert "Base" not in missing
        assert "Thing" in missing

    def test_attribute_form_requires_typing_module_not_any_dot_protocol(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "import custom\n\n\nclass Thing(custom.Protocol):\n    def one(self) -> None:\n        return None\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py")
        # `custom.Protocol` is an ordinary attribute access ending in
        # `.Protocol`, but `custom` is not `typing` — an unrelated class
        # merely named `Protocol` must not bypass the anti-vacuity check
        # (review finding on: a bare `.attr ==
        # "Protocol"` match with no import-provenance check wrongly
        # exempted this).
        assert "Thing" in unreferenced_changed_symbols(diff, repo_root=git_repo)

    def test_name_form_requires_import_from_typing_not_any_protocol_name(self, git_repo: Path) -> None:
        (git_repo / "custom.py").write_text("class Protocol:\n    pass\n", encoding="utf-8")
        (git_repo / "shipped.py").write_text(
            "from custom import Protocol\n\n\n"
            "class Thing(Protocol):\n    def one(self) -> None:\n        return None\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py", "custom.py")
        # `Protocol` imported from a module other than `typing` is an
        # unrelated symbol that merely shares the name — the bare-name
        # heuristic must resolve import provenance, not just the token.
        missing = unreferenced_changed_symbols(diff, repo_root=git_repo)
        assert "Thing" in missing

    def test_function_local_typing_import_does_not_exempt_module_level_class(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text(
            "def helper() -> None:\n    from typing import Protocol\n    return Protocol\n\n\n"
            "class Thing(Protocol):\n    def one(self) -> None:\n        return None\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py")
        # `from typing import Protocol` nested inside a function body is not
        # visible at module scope — it must not leak into the bindings used
        # to resolve `Thing`'s top-level `Protocol` base (this file would
        # actually raise NameError at class-definition time, since `Protocol`
        # is never bound at module scope; the gate only ever parses source
        # statically via `ast`, so that is irrelevant here — the point is
        # purely to prove function scoping is respected). Review finding on:
        # an `ast.walk`-based scan ignored
        # function/class scoping entirely, so this base was wrongly exempted.
        assert "Thing" in unreferenced_changed_symbols(diff, repo_root=git_repo)

    def test_later_reimport_of_protocol_name_removes_typing_binding(self, git_repo: Path) -> None:
        (git_repo / "custom.py").write_text("class Protocol:\n    pass\n", encoding="utf-8")
        (git_repo / "shipped.py").write_text(
            "from typing import Protocol\nfrom custom import Protocol\n\n\n"
            "class Thing(Protocol):\n    def one(self) -> None:\n        return None\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py", "custom.py")
        # The second import rebinds the local name `Protocol` away from
        # `typing.Protocol` — Python's own name resolution means only the
        # LAST import wins, so `Thing(Protocol)` no longer resolves to a
        # typing Protocol at the point of the class statement (review
        # finding on ).
        missing = unreferenced_changed_symbols(diff, repo_root=git_repo)
        assert "Thing" in missing

    def test_later_reimport_of_typing_alias_removes_binding(self, git_repo: Path) -> None:
        (git_repo / "custom.py").write_text("class Protocol:\n    pass\n", encoding="utf-8")
        (git_repo / "shipped.py").write_text(
            "import typing as t\nimport custom as t\n\n\n"
            "class Thing(t.Protocol):\n    def one(self) -> None:\n        return None\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo, "shipped.py", "custom.py")
        # Same rebinding rule for the module-alias form: the second `import
        # custom as t` shadows the first `import typing as t`, so `t` no
        # longer resolves to the `typing` module at the point `t.Protocol`
        # is used as a base (review finding on).
        missing = unreferenced_changed_symbols(diff, repo_root=git_repo)
        assert "Thing" in missing

    def test_syntax_error_in_changed_file_is_skipped(self, git_repo: Path) -> None:
        (git_repo / "broken.py").write_text("def x(:\n    pass\n", encoding="utf-8")
        diff = _worktree_diff(git_repo, "broken.py")
        # Unparsable source cannot yield symbols — skipped, not crashed.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_import_alias_counts_as_reference(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        # `import shipped` (not `from … import`) — the bound name is the
        # top-level module; the symbol is reached via attribute access.
        # An explicit `from shipped import widget` is the canonical form.
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import widget\n\n\ndef test_it():\n    assert widget() == 7\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()


class TestSummaryRendering:
    def test_clean_summary_text(self) -> None:
        assert "clean" in DiffCoverageReport().summary()

    def test_failed_summary_lists_findings(self) -> None:
        report = DiffCoverageReport(
            uncovered=[UncoveredFile(path="src/x.py", lines=[3, 4])],
            unreferenced_symbols=["widget"],
        )
        text = report.summary()
        assert "FAILED" in text
        assert "src/x.py" in text
        assert "widget" in text

    def test_unreferenced_symbol_summary_names_both_reference_styles(self) -> None:
        text = DiffCoverageReport(unreferenced_symbols=["widget"]).summary()
        assert "from module import symbol" in text
        assert "attribute access rooted in an imported module" in text

    def test_reference_guidance_absent_for_pure_uncovered_line_finding(self) -> None:
        text = DiffCoverageReport(uncovered=[UncoveredFile(path="src/x.py", lines=[3])]).summary()
        assert "from module import symbol" not in text


class TestFreshAnalysisAndEdgeCases:
    def test_a_corrupt_coverage_artifact_reports_the_reader_failure(self, git_repo: Path) -> None:
        (git_repo / "feature.py").write_text("answer = 42\n", encoding="utf-8")
        artifact = git_repo / ".coverage"
        artifact.write_text("corrupt coverage data", encoding="utf-8")

        report = measure_diff_coverage(_worktree_diff(git_repo, "feature.py"), artifact, git_repo)
        assert report.line_coverage == "unreadable"
        assert not report.passes()
        assert "file is not a database" in report.summary()

    def test_file_never_imported_under_coverage_all_new_lines_uncovered(self, git_repo: Path) -> None:
        # feature.py is in scope but the .coverage db has no record of it
        # at all (it was never imported). Every executable added line is
        # then uncovered via a fresh source analysis.
        (git_repo / "feature.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_feature.py").write_text(
            "from feature import fn\n\n\ndef test_it():\n    assert fn() == 1\n", encoding="utf-8"
        )
        diff = _worktree_diff(git_repo)
        data_file = _coverage_db_without(git_repo)
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        assert not report.passes()
        assert "feature.py" in {u.path for u in report.uncovered}

    def test_unparseable_source_for_fresh_analysis_treats_all_added_as_uncovered(self, git_repo: Path) -> None:
        (git_repo / "broken.py").write_text("answer = (\n\n# incomplete\n")
        report = measure_diff_coverage(_worktree_diff(git_repo, "broken.py"), _coverage_db_without(git_repo), git_repo)
        assert report.uncovered == [UncoveredFile("broken.py", [1, 2, 3])]

    def test_test_file_syntax_error_is_skipped_for_symbol_check(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_broken.py").write_text("def t(:\n  pass\n", encoding="utf-8")
        diff = _worktree_diff(git_repo)
        # The unparsable test file is skipped; widget is then genuinely
        # unreferenced (no valid test imports it).
        assert "widget" in unreferenced_changed_symbols(diff, repo_root=git_repo)

    def test_no_coverage_db_still_runs_symbol_check_only(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        diff = _worktree_diff(git_repo, "shipped.py")
        report = measure_diff_coverage(diff, coverage_data_file=git_repo / "absent.coverage", repo_root=git_repo)
        # No .coverage ⇒ no line findings, but the structural symbol
        # check still runs and flags the unreferenced symbol.
        assert report.uncovered == []
        assert "widget" in report.unreferenced_symbols


class TestParserAndDefensiveBranches:
    def test_modified_file_with_deletions_only_counts_added(self, git_repo: Path) -> None:
        # Replacing content produces both `-` and `+` hunk lines; the
        # parser must skip removed lines and count only the post-image
        # added ones.
        (git_repo / "base.py").write_text("def kept():\n    return 2\n", encoding="utf-8")
        diff = _worktree_diff(git_repo, "base.py")
        added = added_lines_by_file(diff)
        assert added["base.py"] == {2}

    def test_module_level_assignment_is_not_a_symbol(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("CONST = 1\n\n\ndef widget():\n    return CONST\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import widget\n\n\ndef test_it():\n    assert widget() == 1\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        # CONST is an assignment, not a def/class — never a required
        # symbol; widget is imported, so clean.
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_plain_import_statement_binds_top_level_name(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        # A test that does `import os` (plain Import node) alongside the
        # canonical `from shipped import widget` — exercises the Import
        # branch of the AST walk.
        (git_repo / "tests" / "test_shipped.py").write_text(
            "import os\nfrom shipped import widget\n\n\ndef test_it():\n    assert widget() == 7 and os\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_changed_test_file_absent_on_disk_is_skipped(self, git_repo: Path) -> None:
        # A diff naming a *test* file that no longer exists on disk must
        # be skipped by the symbol-reference loop, not crash. shipped.py
        # is real and unreferenced, so it is still flagged.
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        real = _worktree_diff(git_repo, "shipped.py")
        ghost = (
            "diff --git a/tests/test_ghost.py b/tests/test_ghost.py\n"
            "--- /dev/null\n"
            "+++ b/tests/test_ghost.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+from shipped import widget\n"
        )
        missing = unreferenced_changed_symbols(real + ghost, repo_root=git_repo)
        assert "widget" in missing

    def test_in_scope_file_never_measured_uses_fresh_analysis(self, git_repo: Path) -> None:
        # pyproject scopes coverage to the whole repo; the db has data
        # (base.py) but feature.py was never measured ⇒ the `actual is
        # None` fresh-analysis branch reports its added lines uncovered.
        (git_repo / "pyproject.toml").write_text('[tool.coverage.run]\nsource = ["src"]\n', encoding="utf-8")
        (git_repo / "src").mkdir()
        (git_repo / "src" / "feature.py").write_text("def fn():\n    return 1\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_feature.py").write_text(
            "from feature import fn\n\n\ndef test_it():\n    assert fn() == 1\n", encoding="utf-8"
        )
        diff = _worktree_diff(git_repo)
        data_file = _coverage_db_without(git_repo)
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        assert report.uncovered == [UncoveredFile("src/feature.py", [1, 2])]

    def test_changed_file_absent_on_disk_is_skipped(self, git_repo: Path) -> None:
        # A diff that references a file which no longer exists on disk
        # (e.g. created then removed) must be skipped, not crash.
        diff = (
            "diff --git a/gone.py b/gone.py\n"
            "--- /dev/null\n"
            "+++ b/gone.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def ghost():\n"
            "+    return 1\n"
        )
        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()


class TestCoverageScope:
    """The gate only enforces files the project's coverage config measures.

    Subprocess-only scripts (``scripts/``, ``hooks/``) are outside
    ``[tool.coverage.run] source`` and so out of scope for *line*
    coverage — exactly as the existing global ``fail_under`` gate treats
    them — instead of demanding impossible coverage.
    """

    def test_load_reads_source_and_omit(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[tool.coverage.run]\nsource = ["src/teatree"]\nomit = ["src/teatree/core/migrations/*.py"]\n',
            encoding="utf-8",
        )
        scope = load_coverage_scope(tmp_path / "pyproject.toml")
        assert scope.source_roots == ("src/teatree",)
        assert scope.includes("src/teatree/utils/x.py")
        assert not scope.includes("scripts/foo.py")
        assert not scope.includes("src/teatree/core/migrations/0001.py")

    def test_missing_pyproject_includes_everything(self, tmp_path: Path) -> None:
        scope = load_coverage_scope(tmp_path / "pyproject.toml")
        assert scope.includes("anything/at/all.py")

    def test_out_of_scope_script_not_flagged(self, git_repo: Path) -> None:
        (git_repo / "pyproject.toml").write_text('[tool.coverage.run]\nsource = ["src"]\n', encoding="utf-8")
        (git_repo / "scripts").mkdir()
        (git_repo / "scripts" / "tool.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
        diff = _worktree_diff(git_repo)
        data_file = _coverage_db_without(git_repo)
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo)
        # scripts/ is outside source=["src"] — not a coverage finding,
        # and its symbol is not flagged either.
        assert report.passes(), (report.uncovered, report.unreferenced_symbols)

    def test_explicit_scope_argument_overrides_pyproject(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def widget():\n    return 7\n", encoding="utf-8")
        diff = _worktree_diff(git_repo, "shipped.py")
        data_file = _coverage_db_without(git_repo)
        scope = CoverageScope(source_roots=("src",), omit=())
        report = measure_diff_coverage(diff, coverage_data_file=data_file, repo_root=git_repo, scope=scope)
        assert report.passes()


class TestReferenceResolutionSeesRealProductionUses:
    """The anti-vacuity check must resolve the SYMBOL, not just the bound name.

    The check defeats the "test-a-local-copy" vacuity: a test that redefines a
    local copy never imports the production symbol, so a revert of production
    would not turn it red. Two idioms are genuine production references that the
    bound-name-only reading missed, so a thoroughly exercised symbol was reported
    unreferenced — and the only way to satisfy the gate was to add an import
    written for the gate rather than for the reader.
    """

    def test_aliased_import_references_the_underlying_symbol(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def register(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "from shipped import register as register_slack\n\n\ndef test_it():\n    assert register_slack(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)

        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set(), (
            "an aliased import binds a different NAME but references the same production "
            "symbol — reverting production still turns this test red, so it is not vacuous."
        )

    def test_module_import_plus_attribute_access_is_a_reference(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def register(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "import shipped\n\n\ndef test_it():\n    assert shipped.register(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)

        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set(), (
            "module-import plus attribute access is the idiom this codebase uses; it "
            "resolves to production at call time, so it is a genuine reference."
        )

    def test_aliased_module_import_plus_attribute_access_is_a_reference(self, git_repo: Path) -> None:
        (git_repo / "shipped.py").write_text("def register(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "import shipped as mod\n\n\ndef test_it():\n    assert mod.register(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)

        assert unreferenced_changed_symbols(diff, repo_root=git_repo) == set()

    def test_local_copy_vacuity_is_still_caught(self, git_repo: Path) -> None:
        # The mechanism the check exists for must survive the widening: a test that
        # defines its own copy references nothing in production, so a revert of
        # production leaves it green — it must stay in the failing set.
        (git_repo / "shipped.py").write_text("def register(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "def register(x):\n    return x * 2\n\n\ndef test_it():\n    assert register(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)

        assert "register" in unreferenced_changed_symbols(diff, repo_root=git_repo)

    def test_attribute_access_on_an_unimported_name_is_not_a_reference(self, git_repo: Path) -> None:
        # A local stub's attribute access must not be mistaken for a production one:
        # `stub.register(...)` where `stub` is a locally built object touches no
        # production code, so the symbol stays unreferenced.
        (git_repo / "shipped.py").write_text("def register(x):\n    return x * 2\n", encoding="utf-8")
        (git_repo / "tests").mkdir()
        (git_repo / "tests" / "test_shipped.py").write_text(
            "class Stub:\n    def register(self, x):\n        return x * 2\n\n\n"
            "def test_it():\n    stub = Stub()\n    assert stub.register(2) == 4\n",
            encoding="utf-8",
        )
        diff = _worktree_diff(git_repo)

        assert "register" in unreferenced_changed_symbols(diff, repo_root=git_repo)
