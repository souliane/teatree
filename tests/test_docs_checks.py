# test-path: cross-cutting
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.hooks import check_docs
from teatree.quality.docs_map import CHECK_RULES, load_map
from teatree.quality.docs_refs import check_github_anchors, check_links

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def checked_repo(tmp_path: Path) -> Path:
    values = {
        "src/teatree/demo.py": "class Model:\n    def act(self):\n        return 1\n",
        "src/teatree/config/declared_keys.txt": "known_setting\n",
        "docs/demo.md": "# Demo\n\n`src/teatree/demo.py::Model.act`\n\n`t3 loop status`\n",
        "docs/docs-map.toml": """[[page]]
path="docs/demo.md"
title="Demo"
summary="Mechanism"
covers=["src/teatree/**"]
generated=[]
reviewed_at="unreviewed"
[coverage]
package_roots=["src/teatree"]
loose_module_roots=["src/teatree"]
top_level_dirs=[]
[checks]
corpus=["docs/**/*.md"]
rules=["map","coverage","symbols","line_numbers","links","settings_keys","commands"]
""",
    }
    for name, text in values.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git = shutil.which("git") or "/usr/bin/git"
    subprocess.run([git, "init", "-q", "-b", "main", str(tmp_path)], check=True, env=env)
    subprocess.run([git, "-C", str(tmp_path), "add", "src", "docs"], check=True, env=env)
    return tmp_path


def test_a_page_argument_limits_the_findings_to_that_page(checked_repo: Path) -> None:
    other = checked_repo / "docs/other.md"
    other.write_text("# Other\n\n`src/teatree/missing.py`\n")
    subprocess.run(["git", "-C", str(checked_repo), "add", "docs"], check=True)

    whole_tree = {finding.path for finding in check_docs.check_tree(checked_repo)}
    demo_only = check_docs.check_tree(checked_repo, pages=frozenset({"docs/demo.md"}))
    other_only = check_docs.check_tree(checked_repo, pages=frozenset({"docs/other.md"}))

    assert "docs/other.md" in whole_tree
    assert demo_only == []
    assert other_only
    assert {finding.path for finding in other_only} == {"docs/other.md"}


def run_checker(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/hooks/check_docs.py"), "--root", str(root)],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "defect",
    [
        "`src/teatree/missing.py`",
        "`src/teatree/demo.py::Invented`",
        "[missing](absent.md)",
        "[anchor](#invented)",
        "`src/teatree/demo.py:99`",
        "`settings.invented_setting`",
        "`t3 invented-group leaf`",
    ],
)
def test_public_checker_rejects_planted_defects_and_accepts_clean_control(checked_repo: Path, defect: str) -> None:
    assert run_checker(checked_repo).returncode == 0
    path = checked_repo / "docs/demo.md"
    path.write_text(path.read_text() + f"\n{defect}\n")
    result = run_checker(checked_repo)
    assert result.returncode == 1
    assert "docs/demo.md" in result.stdout


def enable_rules(root: Path, *rules: str) -> None:
    mapping = root / "docs/docs-map.toml"
    mapping.write_text(
        mapping.read_text().replace('"commands"]', '"commands",' + ",".join(f'"{rule}"' for rule in rules) + "]")
    )


def test_public_checker_runs_the_map_rule(checked_repo: Path) -> None:
    mapping = checked_repo / "docs/docs-map.toml"
    mapping.write_text(
        mapping.read_text()
        + '[[page]]\npath="docs/ghost.md"\ntitle="Ghost"\nsummary="Absent"\ncovers=["src/teatree/**"]\n'
        + 'generated=[]\nreviewed_at="unreviewed"\n'
    )
    result = run_checker(checked_repo)
    assert result.returncode == 1
    assert "docs/ghost.md: map: mapped page is missing or untracked" in result.stdout


def test_public_checker_runs_the_coverage_rule(checked_repo: Path) -> None:
    mapping = checked_repo / "docs/docs-map.toml"
    mapping.write_text(mapping.read_text().replace("top_level_dirs=[]", 'top_level_dirs=["scripts"]'))
    (checked_repo / "scripts").mkdir()
    (checked_repo / "scripts/tool.py").write_text("VALUE = 1\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(
        [shutil.which("git") or "/usr/bin/git", "-C", str(checked_repo), "add", "scripts"], check=True, env=env
    )
    result = run_checker(checked_repo)
    assert result.returncode == 1
    assert "docs/docs-map.toml: coverage: uncovered source: scripts" in result.stdout


def test_public_checker_runs_the_facts_rule(checked_repo: Path) -> None:
    (checked_repo / "pyproject.toml").write_text(
        '[project]\nrequires-python = ">=3.13"\n[tool.coverage.report]\nfail_under = 93\n'
    )
    enable_rules(checked_repo, "facts")
    assert run_checker(checked_repo).returncode == 0
    page = checked_repo / "docs/demo.md"
    page.write_text(page.read_text() + "\nThe floor is >= 80% coverage.\n")
    result = run_checker(checked_repo)
    assert result.returncode == 1
    assert "docs/demo.md: facts: coverage floor is 93%, found 80%" in result.stdout


def test_public_checker_fails_closed_on_an_internal_error(checked_repo: Path) -> None:
    (checked_repo / "docs/docs-map.toml").write_text("[[page\n")
    result = run_checker(checked_repo)
    assert result.returncode == 1
    assert "Documentation check failed" in result.stdout


def test_advisory_staleness_reports_unknown_history_without_failing(
    checked_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["check_docs.py", "--root", str(checked_repo), "--advisory-staleness"])
    assert check_docs.main() == 0
    assert "Documentation history unknown" in capsys.readouterr().out


def test_the_checker_refuses_a_shipped_map_without_the_full_rule_set(
    checked_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert [finding.rule for finding in check_docs.check_tree(checked_repo, require_all_rules=True)] == ["rules"]
    monkeypatch.setattr(check_docs, "SHIPPED_ROOT", checked_repo.resolve())
    monkeypatch.setattr(sys, "argv", ["check_docs.py", "--root", str(checked_repo)])
    assert check_docs.main() == 1
    assert "missing: facts\n" in capsys.readouterr().out


def test_every_link_of_the_shipped_pages_lands_on_the_site_and_on_github() -> None:
    pages = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
    texts = {page.relative_to(ROOT).as_posix(): page.read_text(encoding="utf-8") for page in pages}
    site: dict[Path, frozenset[str]] = {}
    github: dict[Path, frozenset[str]] = {}

    broken = [
        str(finding)
        for path, text in texts.items()
        for finding in (
            *check_links(path, text, ROOT, anchor_cache=site),
            *check_github_anchors(path, text, ROOT, anchor_cache=github),
        )
    ]

    assert broken == []
    assert len(github) > 10, "the walk followed almost no link to a heading"


def test_the_shipped_map_enables_every_documentation_rule() -> None:
    assert load_map(ROOT).rules == CHECK_RULES
    assert check_docs.check_rule_set(load_map(ROOT)) == []


def test_command_rule_uses_existing_parser_with_supplied_registry() -> None:
    registry = ({"t3", "t3 tool", "t3 tool known"}, {"t3", "t3 tool"}, {"t3 tool known": frozenset({"--deep"})})

    assert check_docs.check_commands("page.md", "`t3 tool known --deep`", registry) == []
    assert check_docs.check_commands("page.md", "`t3 invented group`", registry)
    assert check_docs.check_commands("page.md", "`t3 tool known --shallow`", registry)


@pytest.mark.parametrize(
    ("command", "expected"),
    [("t3 tool", []), ("t3 invented", ["unknown command: t3 invented known --deep"])],
)
def test_a_command_wrapped_by_a_help_table_is_read_whole(command: str, expected: list[str]) -> None:
    registry = ({"t3", "t3 tool", "t3 tool known"}, {"t3", "t3 tool"}, {"t3 tool known": frozenset({"--deep"})})
    table = (
        f"│ --deep    Read back via `{command}   │\n"
        "│           known --deep`.             │\n"
        "│ --other   Another row.               │\n"
    )

    assert [finding.message for finding in check_docs.check_commands("page.md", table, registry)] == expected


def test_a_wrapped_command_with_a_flag_it_does_not_take_is_still_refused() -> None:
    registry = ({"t3", "t3 tool", "t3 tool known"}, {"t3", "t3 tool"}, {"t3 tool known": frozenset({"--deep"})})

    assert check_docs.check_commands("page.md", "│ see `t3 tool known  │\n│ --shallow` for it  │\n", registry)


def test_a_git_setting_is_known_only_when_the_code_declares_it(checked_repo: Path) -> None:
    (checked_repo / "docs/demo.md").write_text("# Demo\n\nThe `teatree.targetBranch` git setting.\n")
    undeclared = run_checker(checked_repo)
    assert undeclared.returncode == 1
    assert "missing symbol: teatree.targetBranch" in undeclared.stdout

    (checked_repo / "src/teatree/demo.py").write_text('BASE_CONFIG_KEY = "teatree.targetBranch"\n')
    assert run_checker(checked_repo).returncode == 0


@pytest.mark.parametrize(
    ("markdown", "valid", "invalid"),
    [
        ("## __Bold__\n", "bold", "__bold__"),
        ("## [Title][label]\n\n[label]: https://example.invalid\n", "title", "titlelabel"),
        ("Setext heading\n=============\n", "setext-heading", "invented"),
        ("````\n```\n## Example only\n```\n````\n\n## Actual\n", "actual", "example-only"),
        ('## <a id="123:other"></a>A\n', "123:other", "a-123other"),
    ],
)
def test_public_checker_matches_rendered_docs_anchors(
    checked_repo: Path, markdown: str, valid: str, invalid: str
) -> None:
    path = checked_repo / "docs/demo.md"
    path.write_text(markdown + f"\n[correct](#{valid})\n")
    assert run_checker(checked_repo).returncode == 0
    path.write_text(markdown + f"\n[incorrect](#{invalid})\n")
    assert run_checker(checked_repo).returncode == 1


@pytest.mark.parametrize(
    "link",
    [
        "````\n```\nExample\n````\n\n[link](#{anchor})\n",
        "[link][reference]\n\n[reference]: #{anchor}\n",
        "[link](<#{anchor}>)\n",
    ],
)
def test_public_checker_checks_all_rendered_markdown_link_forms(checked_repo: Path, link: str) -> None:
    path = checked_repo / "docs/demo.md"
    path.write_text("# Demo\n\n" + link.format(anchor="missing-anchor"))
    bad = run_checker(checked_repo)
    assert bad.returncode == 1
    assert "missing link anchor" in bad.stdout
    path.write_text("# Demo\n\n" + link.format(anchor="demo"))
    assert run_checker(checked_repo).returncode == 0


def test_command_registry_is_the_live_command_tree_and_needs_no_django(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "does.not.exist")
    monkeypatch.setenv("T3_CONFIG", "/missing/local-installation.toml")
    paths, groups, options = check_docs.command_registry()
    assert "t3 loop status" in options
    assert {"t3 loop", "t3 loop status"} <= paths
    assert "t3 loop" in groups
    assert not {"t3 loop status", "t3 invented"} & groups
    assert "t3 invented" not in paths


def test_settings_key_rule_distinguishes_settings_files_modules_and_actual_access() -> None:
    text = (
        "`settings.py` `settings.json` `settings.template` `core.settings.seed_editing` "
        "`src/teatree/config/settings.py` `settings.known_setting` `UserSettings.known_setting`"
    )
    known = frozenset({"known_setting"})
    assert check_docs.check_settings("page.md", text, known) == []
    assert check_docs.check_settings("page.md", "`UserSettings.invented_setting`", known)
