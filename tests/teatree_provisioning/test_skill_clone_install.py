import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from teatree.provisioning import skill_clone_install
from teatree.provisioning.skill_clone_install import (
    CloneInstall,
    InstallPolicy,
    _cache_name,
    _export_ref,
    install_published_skills,
)
from teatree.provisioning.skill_drift import PublishedSkills, SkillSourceClone
from tests._git_repo import make_git_repo, run_git


@pytest.mark.parametrize(
    ("result", "prefix"),
    [
        (CloneInstall("team", ref="main", already_loadable=("alpha",)), "OK"),
        (CloneInstall("team", ref="main"), "OK"),
        (CloneInstall("team", ref="main", installed=("alpha",)), "OK"),
        (CloneInstall("team", unavailable="offline"), "WARN"),
    ],
)
def test_clone_install_render_covers_every_outcome(result: CloneInstall, prefix: str) -> None:
    assert result.render().startswith(prefix)


def test_clone_install_render_caps_long_installed_lists() -> None:
    result = CloneInstall("team", installed=tuple(f"skill-{index}" for index in range(10)))

    assert "(+2 more)" in result.render()


def test_export_ref_materializes_once_and_reuses_the_stamp(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    (repo / "skill.txt").write_text("body", encoding="utf-8")
    run_git(repo, "add", "skill.txt")
    run_git(repo, "commit", "-q", "-m", "skill")
    destination = tmp_path / "cache" / "export"
    destination.mkdir(parents=True)
    (destination / "partial.txt").write_text("partial", encoding="utf-8")

    assert _export_ref(repo, "HEAD", destination)
    assert (destination / "skill.txt").read_text(encoding="utf-8") == "body"
    assert _export_ref(repo, "HEAD", destination)

    fresh = tmp_path / "cache" / "fresh"
    assert _export_ref(repo, "HEAD", fresh)
    assert (fresh / "skill.txt").is_file()


def test_export_ref_failure_cleans_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = subprocess.CompletedProcess(["git"], 1, "", "offline")
    monkeypatch.setattr(skill_clone_install, "run_allowed_to_fail", lambda *_args, **_kwargs: failure)
    destination = tmp_path / "cache" / "export"

    assert not _export_ref(tmp_path / "repo", "HEAD", destination)
    assert list((tmp_path / "cache").glob("export.partial.*")) == []


def test_cache_name_uses_commit_or_ref_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    success = subprocess.CompletedProcess(["git"], 0, "abc123\n", "")
    monkeypatch.setattr(skill_clone_install, "run_allowed_to_fail", lambda *_args, **_kwargs: success)
    assert _cache_name("team/skills", tmp_path, "origin/main") == "team-skills@abc123"

    failure = subprocess.CompletedProcess(["git"], 1, "", "")
    monkeypatch.setattr(skill_clone_install, "run_allowed_to_fail", lambda *_args, **_kwargs: failure)
    assert _cache_name("team skills", tmp_path, "origin/main") == "team-skills@origin-main"


def _skill(repo: Path, directory: str, name: str, body: str = "published") -> None:
    (repo / directory).mkdir(parents=True, exist_ok=True)
    (repo / directory / "SKILL.md").write_text(f"---\nname: {name}\n---\n\n{body}\n", encoding="utf-8")


@pytest.fixture
def source(tmp_path: Path) -> SkillSourceClone:
    repo = make_git_repo(tmp_path / "repo")
    _skill(repo, "skills/alpha", "alpha")
    _skill(repo, "skills/beta", "beta")
    (repo / "skills" / "beta" / "notes.md").write_text("beta notes\n", encoding="utf-8")
    (repo / "skills" / "beta" / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "skills" / "beta" / "run.sh").chmod(0o755)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "publish")
    return SkillSourceClone(label="team/skills", paths=[str(repo)], ref="HEAD")


def _install(
    source: SkillSourceClone, tmp_path: Path, demand: set[str], policy: InstallPolicy | None = None
) -> CloneInstall:
    return install_published_skills(
        source,
        cache_root=tmp_path / "cache",
        destination=tmp_path / "installed",
        demand_names=demand,
        policy=policy or InstallPolicy(),
    )


def _landed(tmp_path: Path) -> list[str]:
    folder = tmp_path / "installed"
    return sorted(entry.name for entry in folder.iterdir()) if folder.exists() else []


def test_only_demanded_published_skills_are_put_in_place(tmp_path: Path, source: SkillSourceClone) -> None:
    result = _install(source, tmp_path, {"alpha", "not-published"})

    assert (result.installed, result.verified) == (("alpha",), True)
    assert _landed(tmp_path) == ["alpha"]


def test_every_file_of_a_skill_lands_with_its_bytes_and_a_script_stays_runnable(
    tmp_path: Path, source: SkillSourceClone
) -> None:
    _install(source, tmp_path, {"beta"})

    assert (tmp_path / "installed" / "beta" / "notes.md").read_text(encoding="utf-8") == "beta notes\n"
    assert os.access(tmp_path / "installed" / "beta" / "run.sh", os.X_OK)


def test_empty_demand_does_no_source_or_install_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_resolved(_clone: SkillSourceClone) -> PublishedSkills:
        message = "source resolution must not run"
        raise AssertionError(message)

    monkeypatch.setattr(skill_clone_install, "resolve_published_skills", fail_if_resolved)

    result = _install(SkillSourceClone(label="team/skills"), tmp_path, set())

    assert not (tmp_path / "cache").exists()
    assert not (tmp_path / "installed").exists()
    assert result.installed == ()


def test_a_copy_that_cannot_be_written_is_reported_with_why(
    tmp_path: Path, source: SkillSourceClone, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(skill_clone_install.shutil, "copy", refuse)

    result = _install(source, tmp_path, {"alpha"})

    assert result.unverified == (("alpha", "it could not be copied into place (No space left on device)"),)
    assert result.render().splitlines()[-1].startswith("WARN")
    assert _landed(tmp_path) == []


def test_unmeasurable_source_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        skill_clone_install,
        "resolve_published_skills",
        lambda _clone: PublishedSkills(label="team", unmeasurable="missing clone"),
    )

    result = _install(SkillSourceClone(label="team"), tmp_path, {"alpha"})

    assert result.unavailable == "missing clone"


def test_source_with_no_matching_demand_does_not_export(
    tmp_path: Path, source: SkillSourceClone, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(skill_clone_install, "_export_ref", lambda *_args: pytest.fail("export must not run"))

    result = _install(source, tmp_path, {"other"})

    assert result.installed == ()


def test_export_failure_is_unavailable(
    tmp_path: Path, source: SkillSourceClone, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(skill_clone_install, "_export_ref", lambda *_args: False)

    result = _install(source, tmp_path, {"alpha"})

    assert "could not export" in result.unavailable


def test_a_matching_copy_is_left_alone_and_an_edited_one_is_written_again(
    tmp_path: Path, source: SkillSourceClone
) -> None:
    _install(source, tmp_path, {"alpha", "beta"})
    (tmp_path / "installed" / "beta" / "notes.md").write_text("edited on the box\n", encoding="utf-8")

    result = _install(source, tmp_path, {"alpha", "beta"})

    assert (result.installed, result.already_loadable) == (("beta",), ("alpha",))
    assert (tmp_path / "installed" / "beta" / "notes.md").read_text(encoding="utf-8") == "beta notes\n"


def test_empty_label_gets_a_readable_no_work_result(tmp_path: Path) -> None:
    result = _install(SkillSourceClone(), tmp_path, set())

    assert result.label == "skill source"


_PIN = "team/skills/alpha#1f20bef3f59b85ad7b52718f822e37c4478a3ff5"


def test_a_source_publishing_a_pinned_name_is_not_installed_over_it_and_the_warn_names_everything(
    tmp_path: Path, source: SkillSourceClone
) -> None:
    result = _install(source, tmp_path, {"alpha", "beta"}, InstallPolicy(pinned={"alpha": _PIN}))

    assert _landed(tmp_path) == ["beta"]
    assert result.refused_pins == (_PIN,)
    warn = result.render().splitlines()[-1]
    assert warn.startswith("WARN")
    assert all(part in warn for part in (source.label, result.ref, _PIN, "bump the pin"))


def test_a_pinned_name_that_is_the_only_demand_installs_nothing_and_still_warns(
    tmp_path: Path, source: SkillSourceClone
) -> None:
    result = _install(source, tmp_path, {"alpha"}, InstallPolicy(pinned={"ALPHA": _PIN}))

    assert _landed(tmp_path) == []
    assert result.refused_pins == (_PIN,)
    assert result.render().startswith("OK")
    assert "WARN" in result.render()


def test_a_pin_this_source_does_not_publish_or_nobody_demands_is_silent(
    tmp_path: Path, source: SkillSourceClone
) -> None:
    policy = InstallPolicy(pinned={"gamma": "team/skills/gamma#abc", "beta": "team/skills/beta#abc"})

    result = _install(source, tmp_path, {"alpha", "gamma"}, policy)

    assert result.refused_pins == ()
    assert "WARN" not in result.render()
    assert _landed(tmp_path) == ["alpha"]


def test_a_name_core_ships_is_left_alone_and_is_not_reported_as_a_refused_pin(
    tmp_path: Path, source: SkillSourceClone
) -> None:
    result = _install(source, tmp_path, {"alpha", "beta"}, InstallPolicy(core=frozenset({"Alpha"})))

    assert _landed(tmp_path) == ["beta"]
    assert result.refused_pins == ()
    assert result.collisions == ("alpha",)
    warn = result.render().splitlines()[-1]
    assert warn.startswith("WARN")
    assert all(part in warn for part in (source.label, result.ref, "alpha", "core ships", "rename it"))


def test_a_demanded_skill_published_only_through_a_link_is_installed_as_the_bytes_behind_it(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "source")
    (repo / "SKILL.md").write_text("---\nname: rooted\n---\n\nthe repo is the skill\n", encoding="utf-8")
    (repo / "rooted").mkdir()
    (repo / "rooted" / "SKILL.md").symlink_to("../SKILL.md")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "publish")

    result = _install(SkillSourceClone(label="team/skills", paths=[str(repo)], ref="HEAD"), tmp_path, {"t3:Rooted"})

    installed = tmp_path / "installed" / "rooted" / "SKILL.md"
    assert (result.installed, result.verified) == (("rooted",), True)
    assert not installed.is_symlink()
    assert "the repo is the skill" in installed.read_text(encoding="utf-8")


def _published_repo(tmp_path: Path, skills: dict[str, str]) -> Path:
    repo = make_git_repo(tmp_path / "published")
    for directory, name in skills.items():
        _skill(repo, directory, name)
    return repo


def _commit(repo: Path) -> SkillSourceClone:
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "publish")
    return SkillSourceClone(label="team/skills", paths=[str(repo)], ref="HEAD", all_skills=True)


def test_a_skill_whose_name_climbs_out_leaves_the_folders_around_the_destination_untouched(tmp_path: Path) -> None:
    source = _commit(_published_repo(tmp_path, {"skills/x": "../x", "skills/beta": "beta"}))
    area = tmp_path / "area"

    result = install_published_skills(
        source,
        cache_root=tmp_path / "cache",
        destination=area / "installed",
        demand_names=set(),
        policy=InstallPolicy(),
    )

    assert sorted(entry.name for entry in area.iterdir()) == ["installed"]
    assert sorted(entry.name for entry in (area / "installed").iterdir()) == ["beta"]
    assert result.unverified == (("../x", "its name cannot be a folder name"),)


def test_a_file_path_that_climbs_out_of_its_skill_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _published_repo(tmp_path, {"skills/alpha": "alpha"})
    (repo / "skills" / "beside.md").write_text("beside the skill\n", encoding="utf-8")
    source = _commit(repo)
    published = skill_clone_install.resolve_published_skills(source)
    climbing = {**published.tree.files["alpha"], "../beside.md": run_git(repo, "rev-parse", "HEAD:skills/beside.md")}
    tree = replace(published.tree, files={**published.tree.files, "alpha": climbing})
    monkeypatch.setattr(skill_clone_install, "resolve_published_skills", lambda _clone: replace(published, tree=tree))

    result = _install(source, tmp_path, {"alpha"})

    assert _landed(tmp_path) == []
    assert result.unverified == (("alpha", "it names a file outside its own folder"),)


@pytest.mark.parametrize("target", ["../../../outside.md", "{outside}"])
def test_a_skill_with_a_link_pointing_outside_the_source_is_refused_and_the_others_still_install(
    tmp_path: Path, target: str
) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("not published by the source\n", encoding="utf-8")
    repo = _published_repo(tmp_path, {"skills/alpha": "alpha", "skills/beta": "beta"})
    (repo / "skills" / "alpha" / "extra.md").symlink_to(target.format(outside=outside))
    source = _commit(repo)

    result = _install(source, tmp_path, {"alpha", "beta"})

    assert _landed(tmp_path) == ["beta"]
    assert [name for name, _why in result.unverified] == ["alpha"]
    assert "link skills/alpha/extra.md" in result.render()
