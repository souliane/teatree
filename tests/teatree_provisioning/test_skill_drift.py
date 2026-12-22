"""Installed-vs-source skill comparison — the measurement behind the drift gate.

A skill install is a dereferenced physical copy, so the installed bytes and the
reviewed source can diverge with nothing reporting it. These exercise the real
thing end to end: a real git clone, real ``SKILL.md`` files on disk, no mocks —
including the two properties the copy model exists for (the answer must come from
the reviewed ref, never from whatever branch or dirty state the clone sits on).
"""

from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

from teatree.provisioning.skill_drift import SkillDriftGate, SkillSourceClone
from tests._git_repo import make_git_repo, run_git


def _write_skill(root: Path, directory: str, name: str, body: str = "reviewed") -> Path:
    skill_dir = root / directory
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(f"---\nname: {name}\ndescription: d\n---\n\n{body}\n", encoding="utf-8")
    return skill_md


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """An upstream repo publishing two skills on its default branch."""
    origin = make_git_repo(tmp_path / "origin")
    _write_skill(origin, "python-backend", "python-backend")
    _write_skill(origin, "qa", "qa")
    run_git(origin, "add", "-A")
    run_git(origin, "commit", "-q", "-m", "publish skills")
    return origin


@pytest.fixture
def clone(tmp_path: Path, source: Path) -> Path:
    """A local clone of *source*, so ``origin/HEAD`` resolves as it does in the field."""
    run_git(tmp_path, "clone", "-q", str(source), str(tmp_path / "clone"))
    return tmp_path / "clone"


@pytest.fixture
def installed(tmp_path: Path) -> Path:
    return tmp_path / "installed"


def _clone_config(clone: Path) -> SkillSourceClone:
    return SkillSourceClone(label="team/skills", paths=[str(clone)])


def _gate(
    *search_dirs: Path,
    demanded: Iterable[str] = ("python-backend", "qa"),
    pins: Mapping[str, str] | None = None,
    core: Iterable[str] = (),
) -> SkillDriftGate:
    return SkillDriftGate(search_dirs=search_dirs, pins=pins or {}, core=core, demanded=demanded)


def _commit(repo: Path, message: str = "publish") -> str:
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message)
    return run_git(repo, "rev-parse", "HEAD")


class TestMeasureSkillDrift:
    def test_identical_install_is_clean(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.is_clean
        assert drift.stale == ()
        assert drift.absent == ()

    def test_installed_copy_left_behind_by_a_merged_fix_is_stale(self, clone: Path, installed: Path) -> None:
        # The incident: the source moved on, the copy did not, and nothing said so.
        _write_skill(installed, "python-backend", "python-backend", body="the old instructions")
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.stale == ("python-backend",)
        assert drift.absent == ()

    def test_skill_the_source_publishes_but_nobody_installed_is_absent(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.absent == ("qa",)
        assert drift.stale == ()

    def test_install_identity_is_the_declared_name_not_the_directory(
        self, source: Path, clone: Path, installed: Path
    ) -> None:
        # A skill living at internal/acme-<x>/ installs as <x>; keying on the
        # directory would report every such skill as never installed.
        _write_skill(source, "internal/acme-elite-review", "elite-review")
        run_git(source, "add", "-A")
        run_git(source, "commit", "-q", "-m", "add nested skill")
        run_git(clone, "fetch", "-q", "origin")
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        _write_skill(installed, "elite-review", "elite-review")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.is_clean

    def test_symlinked_skill_entry_is_not_counted_twice(self, source: Path, clone: Path, installed: Path) -> None:
        # The repo points <x>/SKILL.md at its real home; the link blob holds a
        # path, not a skill, so only the target may produce a row.
        _write_skill(source, "internal/acme-elite-review", "elite-review")
        (source / "elite-review").mkdir()
        (source / "elite-review" / "SKILL.md").symlink_to("../internal/acme-elite-review/SKILL.md")
        run_git(source, "add", "-A")
        run_git(source, "commit", "-q", "-m", "add symlinked skill")
        run_git(clone, "fetch", "-q", "origin")
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed, demanded=["python-backend", "qa", "elite-review"]).measure(_clone_config(clone))
        assert drift.absent == ("elite-review",)

    def test_a_stale_reference_file_makes_its_skill_stale(self, source: Path, clone: Path, installed: Path) -> None:
        # A skill installs as its whole directory, so a merged fix landing only in
        # references/ is drift a SKILL.md-only comparison cannot see.
        (source / "qa" / "references").mkdir()
        (source / "qa" / "references" / "checklist.md").write_text("the reviewed checklist\n", encoding="utf-8")
        run_git(source, "add", "-A")
        run_git(source, "commit", "-q", "-m", "publish a reference file")
        run_git(clone, "fetch", "-q", "origin")
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        (installed / "qa" / "references").mkdir()
        (installed / "qa" / "references" / "checklist.md").write_text("the old checklist\n", encoding="utf-8")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.stale == ("qa",)

    def test_a_reference_file_the_install_never_received_makes_its_skill_stale(
        self, source: Path, clone: Path, installed: Path
    ) -> None:
        (source / "qa" / "references").mkdir()
        (source / "qa" / "references" / "checklist.md").write_text("the reviewed checklist\n", encoding="utf-8")
        run_git(source, "add", "-A")
        run_git(source, "commit", "-q", "-m", "publish a reference file")
        run_git(clone, "fetch", "-q", "origin")
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.stale == ("qa",)

    def test_answer_comes_from_the_reviewed_ref_not_the_checked_out_branch(self, clone: Path, installed: Path) -> None:
        # Exactly why the install is a copy: the clone may sit on somebody's WIP
        # branch, and that must not change what "current" means.
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        run_git(clone, "checkout", "-q", "-b", "wip")
        _write_skill(clone, "python-backend", "python-backend", body="half-written experiment")
        run_git(clone, "add", "-A")
        run_git(clone, "commit", "-q", "-m", "wip")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.is_clean

    def test_uncommitted_working_tree_changes_do_not_move_the_verdict(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        _write_skill(clone, "qa", "qa", body="scratch edit, never committed")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.is_clean

    def test_first_search_dir_wins_like_the_loader(self, clone: Path, tmp_path: Path) -> None:
        # The comparison must judge the copy an agent would actually load.
        first, second = tmp_path / "first", tmp_path / "second"
        _write_skill(first, "python-backend", "python-backend", body="the old instructions")
        _write_skill(second, "python-backend", "python-backend")
        _write_skill(second, "qa", "qa")
        drift = _gate(first, second).measure(_clone_config(clone))
        assert drift.stale == ("python-backend",)

    def test_explicit_ref_is_honoured(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        clone_config = SkillSourceClone(label="team/skills", paths=[str(clone)], ref="origin/main")
        drift = _gate(installed).measure(clone_config)
        assert drift.ref == "origin/main"
        assert drift.is_clean

    def test_first_existing_clone_path_wins(self, clone: Path, installed: Path, tmp_path: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        clone_config = SkillSourceClone(label="team/skills", paths=[str(tmp_path / "absent"), str(clone)])
        assert _gate(installed).measure(clone_config).is_clean


class TestInstalledFromTheRightSource:
    def test_a_name_core_owns_is_never_compared_with_an_outside_source(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa", body="whatever core ships under this name")
        drift = _gate(installed, core={"qa"}).measure(_clone_config(clone))
        assert drift.stale == ()
        assert drift.absent == ()
        assert drift.collisions == ("qa",)

    def test_a_name_core_owns_is_not_absent_when_the_source_also_publishes_it(
        self, clone: Path, installed: Path
    ) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        assert _gate(installed, core={"QA"}).measure(_clone_config(clone)).is_clean

    def test_published_but_undemanded_skill_is_not_absent(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        drift = _gate(installed, demanded=["python-backend"]).measure(_clone_config(clone))
        assert drift.absent == ()
        assert drift.is_clean

    def test_demand_matches_the_way_the_installer_matches_it(self, clone: Path, installed: Path) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        drift = _gate(installed, demanded=["t3:QA"]).measure(_clone_config(clone))
        assert drift.absent == ("qa",)

    def test_no_demand_at_all_counts_nothing_absent_but_still_detects_stale_bytes(
        self, clone: Path, installed: Path
    ) -> None:
        _write_skill(installed, "python-backend", "python-backend", body="the old instructions")
        drift = _gate(installed, demanded=[]).measure(_clone_config(clone))
        assert drift.absent == ()
        assert drift.stale == ("python-backend",)

    def test_a_demanded_skill_the_source_does_not_publish_is_not_this_sources_to_supply(
        self, clone: Path, installed: Path
    ) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        assert (
            _gate(installed, demanded=["python-backend", "qa", "published-elsewhere"])
            .measure(_clone_config(clone))
            .is_clean
        )

    def test_a_skill_that_cannot_be_verified_but_is_demanded_and_missing_is_absent_not_unverified(
        self, source: Path, clone: Path, installed: Path
    ) -> None:
        (source / "qa" / "outside.md").symlink_to("/etc/hostname")
        _commit(source)
        run_git(clone, "pull", "-q")
        _write_skill(installed, "python-backend", "python-backend")
        drift = _gate(installed).measure(_clone_config(clone))
        assert drift.absent == ("qa",)
        assert drift.unverified == ()

    def test_first_declared_source_owns_a_name_two_sources_publish(self, tmp_path: Path, installed: Path) -> None:
        clones = []
        for index, body in enumerate(("first source", "second source")):
            origin = make_git_repo(tmp_path / f"origin-{index}")
            _write_skill(origin, "qa", "qa", body=body)
            _commit(origin)
            run_git(tmp_path, "clone", "-q", str(origin), str(tmp_path / f"clone-{index}"))
            clones.append(SkillSourceClone(label=f"source-{index}", paths=[str(tmp_path / f"clone-{index}")]))
        _write_skill(installed, "qa", "qa", body="first source")
        gate = _gate(installed, demanded=["qa"])
        assert gate.measure(clones[0]).is_clean
        assert gate.measure(clones[1]).is_clean

    def test_a_source_with_no_clone_does_not_claim_the_names_of_a_later_one(
        self, clone: Path, installed: Path, tmp_path: Path
    ) -> None:
        _write_skill(installed, "python-backend", "python-backend", body="the old instructions")
        _write_skill(installed, "qa", "qa")
        gate = _gate(installed)
        assert gate.measure(SkillSourceClone(label="gone", paths=[str(tmp_path / "nowhere")])).unmeasurable
        assert gate.measure(_clone_config(clone)).stale == ("python-backend",)


class TestPinnedNames:
    @pytest.fixture
    def pinned_commit(self, source: Path, clone: Path) -> str:
        pinned = run_git(source, "rev-parse", "HEAD")
        _write_skill(source, "qa", "qa", body="moved on")
        _commit(source, "move on")
        run_git(clone, "pull", "-q")
        return pinned

    def test_an_install_at_the_pinned_commit_is_clean_and_one_byte_of_edit_is_stale_against_the_pin(
        self, clone: Path, installed: Path, pinned_commit: str
    ) -> None:
        pins = {"qa": f"owner/repo/qa#{pinned_commit}"}
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        assert _gate(installed, pins=pins).measure(_clone_config(clone)).is_clean

        _write_skill(installed, "qa", "qa", body="reviewed!")
        drift = _gate(installed, pins=pins).measure(_clone_config(clone))
        assert drift.stale_pinned == ("qa",)
        assert drift.stale == ()

    def test_a_pinned_name_that_is_not_installed_reports_nothing_here(
        self, clone: Path, installed: Path, pinned_commit: str
    ) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        assert _gate(installed, pins={"qa": f"owner/repo/qa#{pinned_commit}"}).measure(_clone_config(clone)).is_clean

    @pytest.mark.parametrize(
        ("spec", "why"),
        [
            ("owner/repo/qa", "no 40-hex commit"),
            ("owner/repo/qa#main", "no 40-hex commit"),
            (f"owner/repo/qa#{'b' * 40}", "not in this clone"),
        ],
    )
    def test_a_pin_that_cannot_be_read_is_unverified_with_its_reason(
        self, clone: Path, installed: Path, spec: str, why: str
    ) -> None:
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed, pins={"qa": spec}).measure(_clone_config(clone))
        assert [name for name, _ in drift.unverified] == ["qa"]
        assert why in drift.unverified[0][1]
        assert drift.stale_pinned == ()

    def test_a_pin_subpath_that_is_no_skill_at_the_pinned_commit_is_unverified(
        self, clone: Path, installed: Path, pinned_commit: str
    ) -> None:
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed, pins={"qa": f"owner/repo/elsewhere/qa#{pinned_commit}"}).measure(_clone_config(clone))
        assert "is no skill at the pinned commit" in drift.unverified[0][1]


class TestLinks:
    def test_an_install_matching_a_directory_link_is_clean_and_a_byte_behind_it_is_stale(
        self, source: Path, clone: Path, installed: Path
    ) -> None:
        _write_skill(source, "internal/acme-elite-review", "elite-review")
        (source / "internal" / "acme-elite-review" / "references").mkdir()
        (source / "internal" / "acme-elite-review" / "references" / "rubric.md").write_text(
            "rubric\n", encoding="utf-8"
        )
        (source / "elite-review").symlink_to("internal/acme-elite-review")
        _commit(source)
        run_git(clone, "pull", "-q")
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        _write_skill(installed, "elite-review", "elite-review")
        (installed / "elite-review" / "references").mkdir()
        (installed / "elite-review" / "references" / "rubric.md").write_text("rubric\n", encoding="utf-8")
        gate = _gate(installed, demanded=["python-backend", "qa", "elite-review"])
        assert gate.measure(_clone_config(clone)).is_clean

        (installed / "elite-review" / "references" / "rubric.md").write_text("rubric!\n", encoding="utf-8")
        assert _gate(installed).measure(_clone_config(clone)).stale == ("elite-review",)

    def test_a_link_that_leaves_the_repo_makes_its_skill_unverified_and_no_other(
        self, source: Path, clone: Path, installed: Path
    ) -> None:
        (source / "qa" / "outside.md").symlink_to("/etc/hostname")
        _commit(source)
        run_git(clone, "pull", "-q")
        _write_skill(installed, "python-backend", "python-backend")
        _write_skill(installed, "qa", "qa")
        drift = _gate(installed).measure(_clone_config(clone))
        assert [name for name, _ in drift.unverified] == ["qa"]
        assert drift.stale == ()


class TestUnmeasurable:
    def test_no_clone_anywhere_is_reported_not_swallowed(self, tmp_path: Path, installed: Path) -> None:
        # "I could not check" must never render as "it matches".
        clone_config = SkillSourceClone(label="team/skills", paths=[str(tmp_path / "nowhere")])
        drift = _gate(installed).measure(clone_config)
        assert not drift.is_clean
        assert "no clone" in drift.unmeasurable
        assert drift.stale == ()

    def test_no_declared_path_is_reported(self, installed: Path) -> None:
        drift = _gate(installed).measure(SkillSourceClone(label="team/skills"))
        assert "none declared" in drift.unmeasurable

    def test_unresolvable_ref_is_reported(self, clone: Path, installed: Path) -> None:
        clone_config = SkillSourceClone(label="team/skills", paths=[str(clone)], ref="origin/does-not-exist")
        # The declared ref does not resolve, but origin/HEAD does — the fallback
        # keeps a typo'd ref from blanking the whole comparison.
        assert _gate(installed).measure(clone_config).ref != ""

    def test_repo_without_skills_is_reported_rather_than_clean(self, tmp_path: Path, installed: Path) -> None:
        empty = make_git_repo(tmp_path / "empty-origin")
        run_git(tmp_path, "clone", "-q", str(empty), str(tmp_path / "empty-clone"))
        clone_config = SkillSourceClone(label="team/skills", paths=[str(tmp_path / "empty-clone")])
        drift = _gate(installed).measure(clone_config)
        assert "lists no SKILL.md" in drift.unmeasurable
