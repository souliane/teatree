"""What a git ref publishes as skills, read offline with in-repo symlinks followed.

Real git repos under ``tmp_path``, no mocks: the reader's whole job is turning git objects
into "which skills, with which bytes", so the git objects are the fixture.
"""

from pathlib import Path

import pytest

from teatree.provisioning.skill_drift import SkillDriftGate, SkillSourceClone
from teatree.provisioning.skill_tree import read_skill_tree
from tests._git_repo import make_git_repo, run_git


def _skill(root: Path, directory: str, name: str, body: str = "reviewed") -> None:
    (root / directory).mkdir(parents=True, exist_ok=True)
    (root / directory / "SKILL.md").write_text(f"---\nname: {name}\n---\n\n{body}\n", encoding="utf-8")


def _link(root: Path, path: str, target: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).symlink_to(target)


def _blob(repo: Path, path: str) -> str:
    return run_git(repo, "rev-parse", f"HEAD:{path}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_git_repo(tmp_path / "repo")


def _commit(repo: Path) -> None:
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "publish")


def test_a_skill_owns_every_file_under_its_directory(repo: Path) -> None:
    _skill(repo, "qa", "qa")
    (repo / "qa" / "references").mkdir()
    (repo / "qa" / "references" / "checklist.md").write_text("checklist\n", encoding="utf-8")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert tree.names == {"qa/SKILL.md": "qa"}
    assert tree.files["qa"] == {
        "SKILL.md": _blob(repo, "qa/SKILL.md"),
        "references/checklist.md": _blob(repo, "qa/references/checklist.md"),
    }
    assert tree.by_directory == {"qa": "qa"}
    assert tree.unverified == {}


def test_a_nested_skill_keeps_its_own_files(repo: Path) -> None:
    _skill(repo, "outer", "outer")
    _skill(repo, "outer/inner", "inner")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert set(tree.files["outer"]) == {"SKILL.md"}
    assert set(tree.files["inner"]) == {"SKILL.md"}


def test_the_install_name_is_the_declared_name_not_the_directory(repo: Path) -> None:
    _skill(repo, "internal/acme-elite-review", "elite-review")
    _commit(repo)

    assert read_skill_tree(repo, "HEAD").names == {"internal/acme-elite-review/SKILL.md": "elite-review"}


def test_a_skill_file_link_resolves_to_one_row_with_the_target_bytes(repo: Path) -> None:
    _skill(repo, "internal/acme-elite-review", "elite-review")
    _link(repo, "elite-review/SKILL.md", "../internal/acme-elite-review/SKILL.md")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert set(tree.names) == {"internal/acme-elite-review/SKILL.md", "elite-review/SKILL.md"}
    assert tree.files["elite-review"] == {"SKILL.md": _blob(repo, "internal/acme-elite-review/SKILL.md")}
    assert tree.unverified == {}


def test_a_directory_link_publishes_the_skill_it_points_at(repo: Path) -> None:
    _skill(repo, "internal/acme-elite-review", "elite-review")
    (repo / "internal" / "acme-elite-review" / "references").mkdir()
    (repo / "internal" / "acme-elite-review" / "references" / "rubric.md").write_text("rubric\n", encoding="utf-8")
    _link(repo, "elite-review", "internal/acme-elite-review")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert "elite-review/SKILL.md" in tree.names
    assert tree.files["elite-review"]["references/rubric.md"] == _blob(
        repo, "internal/acme-elite-review/references/rubric.md"
    )
    assert tree.by_directory["elite-review"] == "elite-review"
    assert tree.unverified == {}


def test_a_directory_link_resolves_relative_to_the_directory_holding_it(repo: Path) -> None:
    (repo / "shared").mkdir()
    _skill(repo, "shared/real", "linked-only")
    _link(repo, "skills/linked-only", "../shared/real")
    _commit(repo)

    assert read_skill_tree(repo, "HEAD").files["linked-only"]["SKILL.md"] == _blob(repo, "shared/real/SKILL.md")


def test_a_link_inside_a_skill_contributes_the_bytes_it_points_at(repo: Path) -> None:
    _skill(repo, "qa", "qa")
    (repo / "shared").mkdir()
    (repo / "shared" / "rules.md").write_text("one rule\n", encoding="utf-8")
    _link(repo, "qa/references/rules.md", "../../shared/rules.md")
    _commit(repo)

    assert read_skill_tree(repo, "HEAD").files["qa"]["references/rules.md"] == _blob(repo, "shared/rules.md")


def test_a_chain_of_links_is_followed_to_its_end(repo: Path) -> None:
    _skill(repo, "real", "chained")
    _link(repo, "middle", "real")
    _link(repo, "chained", "middle")
    _commit(repo)

    assert read_skill_tree(repo, "HEAD").files["chained"]["SKILL.md"] == _blob(repo, "real/SKILL.md")


def test_the_same_name_with_different_bytes_is_unverified(repo: Path) -> None:
    _skill(repo, "one", "twin", body="first")
    _skill(repo, "two", "twin", body="second")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert "different bytes" in tree.unverified["twin"]


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("/etc/hostname", "absolute"),
        ("../../../outside.md", "leaves the repo"),
        ("missing.md", "points at nothing"),
    ],
)
def test_a_link_inside_a_skill_that_cannot_be_followed_makes_only_that_skill_unverified(
    repo: Path, target: str, reason: str
) -> None:
    _skill(repo, "qa", "qa")
    _skill(repo, "other", "other")
    _link(repo, "qa/references/bad.md", target)
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert reason in tree.unverified["qa"]
    assert "other" not in tree.unverified
    assert "references/bad.md" not in tree.files["qa"]


def test_a_cycle_is_refused_not_followed(repo: Path) -> None:
    _skill(repo, "qa", "qa")
    _link(repo, "qa/a.md", "b.md")
    _link(repo, "qa/b.md", "a.md")
    _commit(repo)

    assert "cycle" in read_skill_tree(repo, "HEAD").unverified["qa"]


def test_a_directory_link_to_an_ancestor_is_refused_not_expanded(repo: Path) -> None:
    _skill(repo, "qa", "qa")
    _link(repo, "qa/loop", "..")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert "cycle" in tree.unverified["qa"]
    assert tree.names == {"qa/SKILL.md": "qa"}


def test_a_skill_file_link_that_leaves_the_repo_names_its_directory_as_unverified(repo: Path) -> None:
    _skill(repo, "other", "other")
    _link(repo, "foo/SKILL.md", "/etc/hostname")
    _commit(repo)

    tree = read_skill_tree(repo, "HEAD")

    assert "absolute" in tree.unverified["foo"]
    assert "foo/SKILL.md" not in tree.names


def test_a_link_outside_every_skill_is_ignored(repo: Path) -> None:
    _skill(repo, "qa", "qa")
    _link(repo, "docs/readme.md", "/etc/hostname")
    _commit(repo)

    assert read_skill_tree(repo, "HEAD").unverified == {}


def test_a_ref_that_lists_no_skill_reads_empty(repo: Path) -> None:
    tree = read_skill_tree(repo, "HEAD")

    assert tree.names == {}
    assert tree.files == {}


def test_an_unreadable_ref_reads_empty_rather_than_raising(repo: Path) -> None:
    assert read_skill_tree(repo, "no-such-ref").names == {}


def test_the_reader_needs_no_remote(tmp_path: Path) -> None:
    origin = make_git_repo(tmp_path / "origin")
    _skill(origin, "qa", "qa")
    _commit(origin)
    run_git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "clone"))
    run_git(tmp_path / "clone", "remote", "remove", "origin")

    assert read_skill_tree(tmp_path / "clone", "HEAD").names == {"qa/SKILL.md": "qa"}


@pytest.mark.parametrize(
    ("bad_relative", "target", "chained"),
    [
        ("bad.md", "/outside-fixture", False),
        ("bad.md", "../../outside-fixture", False),
        ("bad.md", "missing.md", False),
        ("bad.md", "/outside-fixture", True),
        ("nested/SKILL.md", "/outside-fixture", False),
        ("nested/SKILL.md", "/outside-fixture", True),
    ],
)
def test_a_refused_link_reached_through_a_directory_alias_cannot_report_clean(
    repo: Path, tmp_path: Path, bad_relative: str, target: str, *, chained: bool
) -> None:
    _skill(repo, "qa", "qa")
    _skill(repo, "other", "other")
    (repo / "shared").mkdir()
    _link(repo, "qa/references", "../shared")
    source_directory = "shared"
    installed_directory = "qa/references"
    if chained:
        (repo / "deeper-source").mkdir()
        _link(repo, "shared/deeper", "../deeper-source")
        source_directory = "deeper-source"
        installed_directory += "/deeper"
    (repo / source_directory / "good.md").write_text("reviewed reference\n", encoding="utf-8")
    _link(repo, f"{source_directory}/{bad_relative}", target)
    _commit(repo)
    installed = tmp_path / "installed"
    _skill(installed, "qa", "qa")
    _skill(installed, "other", "other")
    (installed / installed_directory).mkdir(parents=True)
    (installed / installed_directory / "good.md").write_text("reviewed reference\n", encoding="utf-8")

    drift = SkillDriftGate(search_dirs=[installed], pins={}, core=(), demanded=["qa", "other"]).measure(
        SkillSourceClone(label="fixture/skills", paths=[str(repo)], ref="HEAD")
    )

    assert not drift.is_clean
    assert tuple(name for name, _reason in drift.unverified) == ("qa",)
