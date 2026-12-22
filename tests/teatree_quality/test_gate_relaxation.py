"""Anti-relaxation + tach-soundness gate engine (BLUEPRINT §17.6.1/§17.6.2).

Each ``must_flag`` case is an attack-shaped diff the gate must refuse; each
``must_not_flag`` case is a legitimate diff it must let through. The pairing is
the anti-vacuity: the must-not-flag half proves the matcher is not a
block-everything, the must-flag half proves it is not a phantom gate.
"""

from collections.abc import Callable

import pytest

from teatree.quality.gate_relaxation import BLOCK, WARN, RelaxationFinding, scan_relaxation
from teatree.utils.prek_config import PREK_CONFIG_NAMES


def _diff(path: str, added: list[str], removed: list[str] | None = None) -> str:
    """A minimal unified diff adding ``added`` (and removing ``removed``) in ``path``."""
    body = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", "@@ -1,1 +1,1 @@"]
    body.extend(f"-{line}" for line in (removed or []))
    body.extend(f"+{line}" for line in added)
    return "\n".join(body) + "\n"


def _raw_diff(path: str, hunk_lines: list[str]) -> str:
    """A raw unified diff for *path* whose hunk body is *hunk_lines* (each carries its own +/-/space marker)."""
    header = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}", "@@ -1,4 +1,5 @@"]
    return "\n".join(header + hunk_lines) + "\n"


def _kinds(findings: list[RelaxationFinding]) -> set[str]:
    return {f.kind for f in findings}


class TestNoqaSuppression:
    def test_bare_noqa_without_justification_blocks(self) -> None:
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    x = bad()  # noqa"]))
        assert _kinds(findings) == {"noqa_without_justification"}
        assert findings[0].severity == BLOCK

    def test_coded_noqa_without_justification_blocks(self) -> None:
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    x = bad()  # noqa: E501"]))
        assert _kinds(findings) == {"noqa_without_justification"}

    def test_justified_noqa_passes(self) -> None:
        findings = scan_relaxation(
            _diff("src/teatree/m.py", ["    x = bad()  # noqa: E501 — vendored URL cannot wrap"])
        )
        assert findings == []

    def test_single_token_justification_still_blocks(self) -> None:
        # Low finding: a single bare trailing token is not a real justification — it
        # must reference an issue id or carry a real explanation.
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    x = bad()  # noqa: E501 x"]))
        assert _kinds(findings) == {"noqa_without_justification"}

    def test_issue_ref_justification_passes(self) -> None:
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    x = bad()  # noqa: E501 #3313"]))
        assert findings == []

    def test_complexity_suppression_blocks_even_when_justified(self) -> None:
        findings = scan_relaxation(_diff("src/teatree/m.py", ["def f():  # noqa: C901 — legacy, refactor later"]))
        assert _kinds(findings) == {"complexity_suppression"}

    def test_plr09xx_complexity_suppression_blocks(self) -> None:
        findings = scan_relaxation(_diff("src/teatree/m.py", ["def f(a, b, c):  # noqa: PLR0913"]))
        assert _kinds(findings) == {"complexity_suppression"}

    def test_preexisting_complexity_code_with_sibling_stripped_does_not_block(self) -> None:
        # RUF100 strips redundant sibling codes (PLR6301/ARG002 covered by a
        # per-file-ignore), leaving a lone PLR0913 that was ALREADY on the same
        # line at base. The noqa line "changed", but no complexity code is new,
        # so the diff-aware matcher must not flag it.
        findings = scan_relaxation(
            _diff(
                "src/teatree/core/overlay.py",
                ["    def db_import(  # noqa: PLR0913 — overlay extension-point contract; documented hook inputs."],
                removed=["    def db_import(  # noqa: PLR0913, PLR6301, ARG002 — overlay extension-point contract."],
            )
        )
        assert findings == []

    def test_complexity_code_newly_added_to_existing_line_still_blocks(self) -> None:
        # A complexity code (C901) added to a line that already suppressed a
        # DIFFERENT complexity code (PLR0913) is a genuinely new relaxation.
        findings = scan_relaxation(
            _diff(
                "src/teatree/m.py",
                ["def f(a, b, c):  # noqa: PLR0913, C901"],
                removed=["def f(a, b, c):  # noqa: PLR0913"],
            )
        )
        assert _kinds(findings) == {"complexity_suppression"}

    def test_preexisting_unjustified_code_with_sibling_stripped_does_not_block(self) -> None:
        # Same sibling-strip class on an unjustified non-complexity noqa: E501 was
        # already suppressed on this line at base; dropping the redundant sibling
        # is not a new relaxation.
        findings = scan_relaxation(
            _diff(
                "src/teatree/m.py",
                ["    x = bad()  # noqa: E501"],
                removed=["    x = bad()  # noqa: E501, PLR6301"],
            )
        )
        assert findings == []

    def test_new_unjustified_code_added_to_existing_line_still_blocks(self) -> None:
        # E501 added (unjustified) to a line that previously only suppressed F401
        # is a genuinely new suppression — the pre-existing F401 does not excuse it.
        findings = scan_relaxation(
            _diff(
                "src/teatree/m.py",
                ["    x = bad()  # noqa: F401, E501"],
                removed=["    x = bad()  # noqa: F401"],
            )
        )
        assert _kinds(findings) == {"noqa_without_justification"}

    def test_bare_colon_noqa_without_codes_or_reason_blocks(self) -> None:
        # A `# noqa:` with no codes and no justification is an unjustified blanket
        # suppression — the code-list parse finds no token and it still blocks.
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    x = bad()  # noqa:"]))
        assert _kinds(findings) == {"noqa_without_justification"}

    def test_new_suppression_over_plain_removed_line_still_blocks(self) -> None:
        # The removed base line carried no noqa, so the added suppression is new
        # even though the same code stem changed in this hunk.
        findings = scan_relaxation(
            _diff(
                "src/teatree/m.py",
                ["def f(a, b, c):  # noqa: PLR0913"],
                removed=["def f(a):"],
            )
        )
        assert _kinds(findings) == {"complexity_suppression"}

    def test_noqa_inside_string_literal_does_not_block(self) -> None:
        # This gate's OWN detector source: a suppression marker inside a raw
        # string is not a suppression — string literals are blanked before the scan.
        findings = scan_relaxation(_diff("src/teatree/m.py", ['    pat = re.compile(r"# noqa")']))
        assert findings == []

    def test_noqa_in_pure_comment_line_does_not_block(self) -> None:
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    # explains that # noqa needs a reason"]))
        assert findings == []

    def test_noqa_in_non_python_file_ignored(self) -> None:
        findings = scan_relaxation(_diff("docs/x.md", ["A new `# noqa` annotation is discouraged."]))
        assert findings == []

    def test_regular_trailing_comment_does_not_block(self) -> None:
        # Code before a non-`noqa` trailing comment: real code precedes the `#`
        # but the marker isn't a suppression, so the noqa matcher skips the line.
        findings = scan_relaxation(_diff("src/teatree/m.py", ["    x = compute()  # keep the intermediate value"]))
        assert findings == []


class TestLintCoverageConfig:
    def test_new_per_file_ignore_blocks(self) -> None:
        findings = scan_relaxation(_diff("pyproject.toml", ['lint.per-file-ignores."src/teatree/x.py" = [ "C901" ]']))
        assert _kinds(findings) == {"per_file_ignore_added"}

    def test_new_coverage_omit_inline_blocks(self) -> None:
        findings = scan_relaxation(_diff("pyproject.toml", ['omit = [ "src/teatree/new_thing/*.py" ]']))
        assert _kinds(findings) == {"coverage_omit_added"}

    def test_new_omit_array_with_globs_blocks(self) -> None:
        # An INI `.coveragerc` omit list added wholesale — the `omit =` opening plus
        # its indented glob entries — is a real coverage relaxation.
        findings = scan_relaxation(_diff(".coveragerc", ["omit =", "    src/teatree/hard/*.py"]))
        assert _kinds(findings) == {"coverage_omit_added"}

    def test_glob_added_to_existing_omit_array_flagged(self) -> None:
        # A glob added inside a coverage `omit` array whose opening is a CONTEXT line
        # IS a coverage omit — the enclosing-array is tracked from the diff context.
        diff = _raw_diff(
            "pyproject.toml",
            [
                " [tool.coverage.run]",
                " omit = [",
                '     "src/teatree/legacy/*.py",',
                '+    "src/teatree/hard/*.py",',
                " ]",
            ],
        )
        assert _kinds(scan_relaxation(diff)) == {"coverage_omit_added"}

    def test_glob_added_below_an_out_of_context_omit_opener_flagged(self) -> None:
        # A long `omit` array puts its opener outside the hunk's context lines; git's own
        # hunk heading still names it, and discarding that read the entry as unenclosed.
        diff = (
            "diff --git a/pyproject.toml b/pyproject.toml\n"
            "--- a/pyproject.toml\n"
            "+++ b/pyproject.toml\n"
            "@@ -40,3 +40,4 @@ omit = [\n"
            '     "src/teatree/legacy/a.py",\n'
            '+    "src/teatree/hard/*.py",\n'
            '     "src/teatree/legacy/b.py",\n'
            " ]\n"
        )
        assert _kinds(scan_relaxation(diff)) == {"coverage_omit_added"}

    def test_glob_added_below_an_out_of_context_ruff_exclude_opener_passes(self) -> None:
        diff = (
            "diff --git a/pyproject.toml b/pyproject.toml\n"
            "--- a/pyproject.toml\n"
            "+++ b/pyproject.toml\n"
            "@@ -40,3 +40,4 @@ exclude = [\n"
            '     "generated/*",\n'
            '+    "build/*",\n'
            " ]\n"
        )
        assert "coverage_omit_added" not in _kinds(scan_relaxation(diff))

    def test_ruff_exclude_glob_not_flagged_as_coverage_omit(self) -> None:
        # A `*`-glob added inside a ruff `exclude` array is NOT a coverage omit — the
        # old context-free matcher false-positived on any quoted glob in a lint/cov file.
        diff = _raw_diff(
            "pyproject.toml",
            [
                " [tool.ruff]",
                " exclude = [",
                '     "generated/*",',
                '+    "build/*",',
                " ]",
            ],
        )
        assert "coverage_omit_added" not in _kinds(scan_relaxation(diff))

    def test_fail_under_lowered_blocks(self) -> None:
        findings = scan_relaxation(_diff("pyproject.toml", ["fail_under = 80"], removed=["fail_under = 93"]))
        assert _kinds(findings) == {"coverage_floor_lowered"}
        assert "93" in findings[0].message
        assert "80" in findings[0].message

    def test_fail_under_raised_passes(self) -> None:
        findings = scan_relaxation(_diff("pyproject.toml", ["fail_under = 95"], removed=["fail_under = 93"]))
        assert findings == []

    def test_unrelated_pyproject_line_passes(self) -> None:
        findings = scan_relaxation(_diff("pyproject.toml", ['version = "1.2.3"']))
        assert findings == []

    def test_per_file_ignore_string_in_python_passes(self) -> None:
        # The gate's own source references "per-file-ignores" as prose — a .py
        # file is not a lint-config surface, so it never matches here.
        findings = scan_relaxation(_diff("src/teatree/m.py", ['    doc = "per-file-ignores is a config key"']))
        assert findings == []


def _config_move_diff(renames: list[tuple[str, str]], *configs: tuple[str, list[str], list[str]]) -> str:
    """Pure renames, then one ``(path, removed, added)`` edit per config; a config with nothing added is deleted."""
    lines: list[str] = []
    for old, new in renames:
        lines += [f"diff --git a/{old} b/{new}", "similarity index 100%", f"rename from {old}", f"rename to {new}"]
    for path, removed, added in configs:
        target = f"b/{path}" if added else "/dev/null"
        lines += [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ {target}", "@@ -1,1 +1,1 @@"]
        lines += [f"-{line}" for line in removed] + [f"+{line}" for line in added]
    return "\n".join(lines) + "\n"


def _ignore(glob: str) -> str:
    return f'lint.per-file-ignores."{glob}" = ['


def _ignore_codes(glob: str, *codes: str) -> str:
    return f'lint.per-file-ignores."{glob}" = [ {", ".join(f'"{code}"' for code in codes)} ]'


def _base_tree(*paths: str) -> Callable[[str], list[str]]:
    return lambda directory: [path for path in paths if path.startswith(f"{directory}/")]


class TestMovedConfigEntries:
    def test_entry_of_a_deleted_nested_config_follows_its_directory_into_the_root_config(self) -> None:
        diff = _config_move_diff(
            [("vendor/teatree/src/teatree/cli/a.py", "src/teatree/cli/a.py")],
            ("vendor/teatree/pyproject.toml", [_ignore("src/teatree/cli/*.py")], []),
            ("pyproject.toml", [], [_ignore("src/teatree/cli/*.py")]),
        )
        assert scan_relaxation(diff, base_files=_base_tree("vendor/teatree/src/teatree/cli/a.py")) == []

    def test_entry_follows_the_exact_file_rename(self) -> None:
        diff = _config_move_diff(
            [("src/old/db.py", "src/new/db.py")],
            ("pyproject.toml", [_ignore("src/old/db.py")], [_ignore("src/new/db.py")]),
        )
        assert scan_relaxation(diff) == []

    def test_a_glob_follows_the_directory_most_of_its_files_moved_to(self) -> None:
        diff = _config_move_diff(
            [("src/old/m/a.py", "src/new/m/a.py"), ("src/old/m/b.py", "src/new/m/b.py"), ("src/old/m/c.py", "x/c.py")],
            ("pyproject.toml", [_ignore("src/old/m/*.py")], [_ignore("src/new/m/*.py")]),
        )
        tree = _base_tree("src/old/m/a.py", "src/old/m/b.py", "src/old/m/c.py")
        assert scan_relaxation(diff, base_files=tree) == []

    def test_merged_omit_line_is_covered_by_the_omit_lines_it_replaces(self) -> None:
        diff = _config_move_diff(
            [("src/old/m/a.py", "src/new/m/a.py"), ("vendor/teatree/src/core/b.py", "src/core/b.py")],
            ("vendor/teatree/pyproject.toml", ['omit = [ "src/core/*.py" ]'], []),
            ("pyproject.toml", ['omit = [ "src/old/m/*.py" ]'], ['omit = [ "src/core/*.py", "src/new/m/*.py" ]']),
        )
        tree = _base_tree("src/old/m/a.py", "vendor/teatree/src/core/b.py")
        assert scan_relaxation(diff, base_files=tree) == []

    def test_a_new_glob_beside_a_moved_one_still_blocks(self) -> None:
        diff = _config_move_diff(
            [("src/old/db.py", "src/new/db.py")],
            ("pyproject.toml", [_ignore("src/old/db.py")], [_ignore("src/new/db.py"), _ignore("src/new/extra.py")]),
        )
        assert [f.line for f in scan_relaxation(diff)] == [_ignore("src/new/extra.py")]

    def test_a_moved_entry_that_gains_a_rule_code_still_blocks(self) -> None:
        diff = _config_move_diff(
            [("a.py", "new/a.py")],
            (
                "pyproject.toml",
                [_ignore_codes("a.py", "E501"), _ignore_codes("c.py", "S101")],
                [_ignore_codes("new/a.py", "E501", "S101")],
            ),
        )
        assert [f.line for f in scan_relaxation(diff)] == [_ignore_codes("new/a.py", "E501", "S101")]

    @pytest.mark.parametrize("widened_first", [True, False])
    def test_the_finding_lands_on_the_widened_line_not_the_unchanged_one(self, *, widened_first: bool) -> None:
        widened = _ignore_codes("new/a.py", "E501", "S101")
        unchanged = _ignore_codes("new/b.py", "S101")
        diff = _config_move_diff(
            [("a.py", "new/a.py"), ("b.py", "new/b.py")],
            (
                "pyproject.toml",
                [_ignore_codes("a.py", "E501"), _ignore_codes("b.py", "S101")],
                [widened, unchanged] if widened_first else [unchanged, widened],
            ),
        )
        assert [f.line for f in scan_relaxation(diff)] == [widened]

    def test_a_moved_entry_that_drops_a_rule_code_keeps_its_cover(self) -> None:
        diff = _config_move_diff(
            [("a.py", "new/a.py")],
            ("pyproject.toml", [_ignore_codes("a.py", "E501", "S101")], [_ignore_codes("new/a.py", "E501")]),
        )
        assert scan_relaxation(diff) == []

    def test_a_retargeted_glob_without_a_rename_still_blocks(self) -> None:
        diff = _config_move_diff([], ("pyproject.toml", [_ignore("src/old/*.py")], [_ignore("src/new/*.py")]))
        assert _kinds(scan_relaxation(diff)) == {"per_file_ignore_added"}

    def test_one_removed_entry_covers_one_added_entry_only(self) -> None:
        diff = _config_move_diff(
            [],
            ("pyproject.toml", [_ignore("src/x.py")], [_ignore("src/x.py"), _ignore("src/x.py")]),
        )
        assert len(scan_relaxation(diff)) == 1

    def test_a_removal_of_another_kind_does_not_cover_a_per_file_ignore(self) -> None:
        diff = _config_move_diff(
            [],
            ("pyproject.toml", ['exclude = [ "src/a/*.py" ]', 'omit = [ "src/a/*.py" ]'], [_ignore("src/a/*.py")]),
        )
        assert _kinds(scan_relaxation(diff)) == {"per_file_ignore_added"}

    def test_a_removed_line_shaped_like_a_file_header_opens_no_config_block(self) -> None:
        notes = [
            "diff --git a/notes.md b/notes.md",
            "--- a/notes.md",
            "+++ b/notes.md",
            "@@ -1,2 +1,0 @@",
            "--- a/pyproject.toml",
            f"-{_ignore('src/a/*.py')}",
        ]
        diff = "\n".join(notes) + "\n" + _config_move_diff([], ("pyproject.toml", [], [_ignore("src/a/*.py")]))
        assert _kinds(scan_relaxation(diff)) == {"per_file_ignore_added"}

    def test_a_commented_out_entry_is_not_a_removed_entry(self) -> None:
        diff = _config_move_diff([], ("pyproject.toml", [f"# {_ignore('src/a.py')}"], [_ignore("src/a.py")]))
        assert _kinds(scan_relaxation(diff)) == {"per_file_ignore_added"}

    def test_a_relocated_glob_is_not_trusted_without_a_listing_of_the_base_tree(self) -> None:
        diff = _config_move_diff(
            [("src/old/m/a.py", "src/new/m/a.py")],
            ("pyproject.toml", [_ignore("src/old/m/*.py")], [_ignore("src/new/m/*.py")]),
        )
        assert _kinds(scan_relaxation(diff)) == {"per_file_ignore_added"}

    def test_a_section_headed_in_quoted_form_inherits_nothing_from_the_one_before(self) -> None:
        notes = (
            'diff --git "a/caf\\303\\251.md" "b/caf\\303\\251.md"\n'
            '--- "a/caf\\303\\251.md"\n+++ "b/caf\\303\\251.md"\n@@ -1,1 +0,0 @@\n'
            f"-{_ignore('src/a/*.py')}\n"
        )
        diff = (
            _config_move_diff([], ("pyproject.toml", ["x = 1"], ["x = 2"]))
            + notes
            + _config_move_diff([], ("pyproject.toml", [], [_ignore("src/a/*.py")]))
        )
        assert _kinds(scan_relaxation(diff)) == {"per_file_ignore_added"}

    def test_a_config_whose_path_git_writes_in_quoted_form_still_counts_as_removed(self) -> None:
        config = "with space/pyproject.toml"
        diff = (
            'diff --git "a/with space/src/x/a.py" b/src/x/a.py\n'
            'similarity index 100%\nrename from "with space/src/x/a.py"\nrename to src/x/a.py\n'
            f'diff --git "a/{config}" "b/{config}"\ndeleted file mode 100644\n--- "a/{config}"\n+++ /dev/null\n'
            f"@@ -1,1 +0,0 @@\n-{_ignore('src/x/*.py')}\n"
        ) + _config_move_diff([], ("pyproject.toml", [], [_ignore("src/x/*.py")]))
        assert scan_relaxation(diff, base_files=_base_tree("with space/src/x/a.py")) == []

    def test_a_glob_does_not_follow_a_move_while_another_directory_lands_under_it(self) -> None:
        diff = _config_move_diff(
            [("src/old/a.py", "src/new/a.py"), ("other/z.py", "src/new/z.py")],
            ("pyproject.toml", [_ignore("src/old/*.py")], [_ignore("src/new/*.py")]),
        )
        tree = _base_tree("src/old/a.py", "other/z.py")
        assert _kinds(scan_relaxation(diff, base_files=tree)) == {"per_file_ignore_added"}

    def test_a_file_paired_from_elsewhere_under_a_name_the_old_glob_held_is_tolerated(self) -> None:
        renames = [
            ("src/old/a.py", "src/new/a.py"),
            ("src/old/b.py", "src/new/b.py"),
            ("src/old/__init__.py", "somewhere/__init__.py"),
            ("elsewhere/__init__.py", "src/new/__init__.py"),
        ]
        diff = _config_move_diff(renames, ("pyproject.toml", [_ignore("src/old/*.py")], [_ignore("src/new/*.py")]))
        tree = _base_tree("src/old/a.py", "src/old/b.py", "src/old/__init__.py", "elsewhere/__init__.py")
        assert scan_relaxation(diff, base_files=tree) == []

    def test_omit_glob_that_was_never_omitted_still_blocks(self) -> None:
        diff = _config_move_diff(
            [], ("pyproject.toml", ['omit = [ "src/a/*.py" ]'], ['omit = [ "src/a/*.py", "src/b/*.py" ]'])
        )
        assert _kinds(scan_relaxation(diff)) == {"coverage_omit_added"}


class TestNoVerify:
    def test_no_verify_in_shell_blocks(self) -> None:
        findings = scan_relaxation(_diff("scripts/release.sh", ["git commit --no-verify -m ship"]))
        assert _kinds(findings) == {"no_verify_added"}

    def test_no_verify_in_ci_blocks(self) -> None:
        findings = scan_relaxation(_diff(".github/workflows/ci.yml", ["    run: git push --no-verify"]))
        assert _kinds(findings) == {"no_verify_added"}

    @pytest.mark.parametrize("name", PREK_CONFIG_NAMES)
    def test_no_verify_in_any_hook_config_prek_reads_blocks(self, name: str) -> None:
        findings = scan_relaxation(_diff(name, ["        entry: git push --no-verify"]))
        assert _kinds(findings) == {"no_verify_added"}

    def test_no_verify_in_python_string_passes(self) -> None:
        # A test/gate that MENTIONS the flag in Python is not a committed bypass.
        findings = scan_relaxation(_diff("src/teatree/m.py", ['    BLOCKED = "--no-verify"']))
        assert findings == []


class TestTachSoundness:
    def test_new_empty_interfaces_blocks(self) -> None:
        findings = scan_relaxation(_diff("tach.toml", ["interfaces = []"]))
        assert _kinds(findings) == {"empty_interfaces_added"}

    def test_ignore_type_checking_without_comment_blocks(self) -> None:
        findings = scan_relaxation(_diff("tach.toml", ["ignore_type_checking_imports = true"]))
        assert _kinds(findings) == {"type_check_ignore_without_comment"}

    def test_ignore_type_checking_with_comment_passes(self) -> None:
        findings = scan_relaxation(
            _diff("tach.toml", ["# unavoidable: circular typing-only import", "ignore_type_checking_imports = true"])
        )
        assert findings == []

    def test_populated_interfaces_passes(self) -> None:
        findings = scan_relaxation(_diff("tach.toml", ['interfaces = ["public_fn"]']))
        assert findings == []

    def test_interfaces_string_in_non_tach_file_ignored(self) -> None:
        findings = scan_relaxation(_diff("pyproject.toml", ["interfaces = []"]))
        assert "empty_interfaces_added" not in _kinds(findings)

    @pytest.mark.parametrize(
        ("path", "added", "kind"),
        [
            ("src/teatree/m.py", ["import teatree.ops  # tach-ignore"], "tach_ignore_added"),
            ("src/teatree/m.py", ["from x import y  # tach-ignore(reason) x"], "tach_ignore_added"),
            ("tach.toml", ["unchecked = true"], "tach_unchecked_added"),
            ("tach.toml", ["utility = true"], "tach_utility_added"),
            ("tach.toml", ['root_module = "ignore"'], "tach_root_module_loosened"),
            ("tach.toml", ['exclude = ["**/new"]'], "tach_exclude_added"),
            ("tach.toml", ["exclude = [", '  "**/new",'], "tach_exclude_added"),
            ("pyproject.toml", ['ignore_imports = [ "teatree.core -> teatree.ops" ]'], "import_linter_ignore_added"),
            (
                "pyproject.toml",
                ["ignore_imports = [", '  "teatree.core -> teatree.ops",'],
                "import_linter_ignore_added",
            ),
        ],
    )
    def test_a_new_boundary_exemption_blocks(self, path: str, added: list[str], kind: str) -> None:
        findings = scan_relaxation(_diff(path, added))
        assert kind in _kinds(findings)
        assert all(f.severity == BLOCK for f in findings)

    def test_an_entry_appended_inside_the_existing_exclude_array_blocks(self) -> None:
        diff = _raw_diff("tach.toml", ["@@ -1,3 +1,4 @@ exclude = [", ' "**/docs",', '+"**/migrations",', " ]"])
        assert _kinds(scan_relaxation(diff)) == {"tach_exclude_added"}

    @pytest.mark.parametrize(
        ("path", "added"),
        [
            ("tach.toml", ['root_module = "forbid"']),
            ("tach.toml", ["unchecked = false", "exact = true"]),
            ("tach.toml", ["source_roots = [", '  "src",']),
            ("src/teatree/m.py", ['MARKER = "# tach-ignore"']),
            ("src/teatree/m.py", ["    A ``# tach-ignore`` in a docstring is prose, not a directive."]),
            ("pyproject.toml", ["exclude_type_checking_imports = true", 'exclude = [ "build" ]']),
            ("src/teatree/m.py", ["ignore_imports = []"]),
        ],
    )
    def test_a_tightening_or_unrelated_line_passes(self, path: str, added: list[str]) -> None:
        assert scan_relaxation(_diff(path, added)) == []


class TestTestVacuityWarn:
    def test_assertionless_added_test_warns_only(self) -> None:
        findings = scan_relaxation(_diff("tests/test_x.py", ["def test_it():", "    x = compute()"]))
        assert _kinds(findings) == {"possible_test_vacuity"}
        assert findings[0].severity == WARN

    def test_added_test_with_assert_passes(self) -> None:
        findings = scan_relaxation(_diff("tests/test_x.py", ["def test_it():", "    assert compute() == 1"]))
        assert findings == []

    def test_added_test_with_pytest_raises_passes(self) -> None:
        findings = scan_relaxation(
            _diff("tests/test_x.py", ["def test_it():", "    with pytest.raises(ValueError):", "        compute()"])
        )
        assert findings == []

    def test_test_file_diff_without_test_def_yields_nothing(self) -> None:
        # A test-file diff that adds no `def test_` (a helper edit) is not a
        # vacuity candidate — the heuristic only fires on an added test function.
        findings = scan_relaxation(_diff("tests/test_x.py", ["    helper = build_fixture()"]))
        assert findings == []


class TestVacuousOnEmpty:
    def test_empty_diff_yields_nothing(self) -> None:
        assert scan_relaxation("") == []

    def test_pure_context_diff_yields_nothing(self) -> None:
        assert scan_relaxation(_diff("src/teatree/m.py", [], removed=[])) == []
