import os
import shutil
import subprocess
from pathlib import Path

import pytest

from teatree.quality.docs_map import check_map, corpus_paths, load_map, matches, tracked_paths


def _git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(
        [shutil.which("git") or "/usr/bin/git", *args], cwd=root, env=env, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def documented_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    for name, text in {
        "src/teatree/demo/__init__.py": '"""Demonstration mechanism."""\n',
        "src/teatree/demo/model.py": "class Model:\n    def act(self):\n        return 1\n",
        "docs/demo.md": "# Demonstration\n\n`src/teatree/demo/model.py::Model.act`\n",
        "docs/docs-map.toml": """[[page]]
path = "docs/demo.md"
title = "Demonstration"
summary = "A mechanism."
covers = ["src/teatree/demo/**"]
generated = []
reviewed_at = "unreviewed"
[coverage]
package_roots = ["src/teatree"]
loose_module_roots = []
top_level_dirs = []
[checks]
corpus = ["docs/**/*.md"]
rules = ["map", "coverage", "symbols", "line_numbers", "links"]
""",
    }.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(tmp_path, "add", "src", "docs")
    _git(tmp_path, "-c", "user.name=Example", "-c", "user.email=example@example.invalid", "commit", "-qm", "base")
    return tmp_path


def test_map_covers_a_real_tracked_package(documented_repo: Path) -> None:
    mapping = load_map(documented_repo)
    assert mapping.pages[0].path == "docs/demo.md"
    assert check_map(mapping, tracked_paths(documented_repo)) == []


def test_map_reports_an_uncovered_added_package(documented_repo: Path) -> None:
    package = documented_repo / "src/teatree/other/__init__.py"
    package.parent.mkdir()
    package.write_text("")
    _git(documented_repo, "add", str(package))
    findings = check_map(load_map(documented_repo), tracked_paths(documented_repo))
    assert any("src/teatree/other" in str(finding) for finding in findings)


@pytest.mark.parametrize("value", ["../escape.md", "/outside.md"])
def test_map_rejects_pages_outside_the_repository(documented_repo: Path, value: str) -> None:
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace("docs/demo.md", value))
    with pytest.raises(ValueError, match="path"):
        load_map(documented_repo)


def test_map_rejects_an_empty_source_glob(documented_repo: Path) -> None:
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace("src/teatree/demo/**", "src/teatree/missing/**"))
    assert any(
        "matches no" in str(finding) for finding in check_map(load_map(documented_repo), tracked_paths(documented_repo))
    )


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('covers = ["src/teatree/demo/**"]', 'covers = "invalid"', "list"),
        ('reviewed_at = "unreviewed"', 'reviewed_at = "broken"', "review base"),
    ],
)
def test_map_rejects_malformed_metadata(documented_repo: Path, old: str, new: str, reason: str) -> None:
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ValueError, match=reason):
        load_map(documented_repo)


def test_map_rejects_duplicate_pages(documented_repo: Path) -> None:
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text() + '\n[[page]]\npath="docs/demo.md"\ncovers=[]\n')
    with pytest.raises(ValueError, match="duplicate"):
        load_map(documented_repo)


def test_map_checks_missing_pages_and_loose_modules(documented_repo: Path) -> None:
    _git(documented_repo, "rm", "--cached", "docs/demo.md")
    assert any(
        finding.path == "docs/demo.md"
        for finding in check_map(load_map(documented_repo), tracked_paths(documented_repo))
    )
    _git(documented_repo, "add", "docs/demo.md")
    (documented_repo / "src/teatree/loose.py").write_text("value = 1\n")
    _git(documented_repo, "add", "src/teatree/loose.py")
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace("loose_module_roots = []", 'loose_module_roots = ["src/teatree"]'))
    assert any(
        "loose.py" in str(finding) for finding in check_map(load_map(documented_repo), tracked_paths(documented_repo))
    )


def test_corpus_and_globstar_treat_direct_children_consistently(documented_repo: Path) -> None:
    mapping = load_map(documented_repo)
    assert corpus_paths(documented_repo, mapping) == (documented_repo / "docs/demo.md",)
    assert matches("src/demo.py", "src/**/*.py")
    assert matches("src/demo", "src/demo/**")
    assert not matches("other/demo.py", "src/**/*.py")


@pytest.mark.parametrize("corpus", ['["../outside/**/*.md"]', '["/private/*.md"]', "[]"])
def test_corpus_cannot_read_outside_the_repository_or_be_empty(documented_repo: Path, corpus: str) -> None:
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace('["docs/**/*.md"]', corpus))
    with pytest.raises(ValueError, match="corpus"):
        load_map(documented_repo)


def test_unknown_rules_cannot_silently_disable_a_misspelled_check(documented_repo: Path) -> None:
    path = documented_repo / "docs/docs-map.toml"
    path.write_text(path.read_text().replace('"symbols"', '"symblos"'))
    with pytest.raises(ValueError, match="rule"):
        load_map(documented_repo)


def test_nested_instructions_must_belong_to_the_checked_corpus(documented_repo: Path) -> None:
    instructions = documented_repo / "src/teatree/demo/CLAUDE.md"
    instructions.write_text("# Local development instructions\n")
    _git(documented_repo, "add", "src/teatree/demo/CLAUDE.md")
    mapping = load_map(documented_repo)
    findings = check_map(mapping, tracked_paths(documented_repo))
    assert any("checked corpus" in str(finding) and "CLAUDE.md" in str(finding) for finding in findings)
    config = documented_repo / "docs/docs-map.toml"
    config.write_text(config.read_text().replace('["docs/**/*.md"]', '["docs/**/*.md", "src/**/*.md"]'))
    assert check_map(load_map(documented_repo), tracked_paths(documented_repo)) == []
