"""``t3 doctor`` skill-supply gates: dispatched-but-absent, and installed-but-stale.

Both close the same silence. An overlay's per-phase ``stage_skills`` map is a
declaration surface no existing provisioning reader sees, so a stage skill that
resolves to nothing loaded nothing while the phase carried on; and an installed
skill is a physical copy, so a merged fix could sit unreached on every box with
``t3 doctor`` reporting green.
"""

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from teatree.cli.doctor.checks_skill_supply import (
    _check_dispatched_overlay_skills,
    _check_skill_source_drift,
    _dispatched_skill_gaps,
)
from teatree.provisioning.skill_drift import SkillSourceClone
from teatree.skill_support.demands import LOOP_SKILLS
from tests._git_repo import make_git_repo, run_git


def _seed_skill(root: Path, name: str, body: str = "reviewed") -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n\n{body}\n", encoding="utf-8")


def _overlay(
    *,
    stage_skills: dict[str, list[str]] | None = None,
    companion_skills: list[str] | None = None,
    pr_review_companion: str = "",
    skill_source_clones: list[SkillSourceClone] | None = None,
) -> SimpleNamespace:
    config = SimpleNamespace(
        stage_skills=stage_skills or {},
        companion_skills=companion_skills or [],
        pr_review_companion=pr_review_companion,
        skill_source_clones=skill_source_clones or [],
    )
    return SimpleNamespace(config=config)


def _source(clone: Path) -> SkillSourceClone:
    return SkillSourceClone(label="team/skills", paths=[str(clone)])


# Every module that binds the registry, not just where it is defined: `skill_sources`
# imports the name at module load, so patching only the definition site leaves the
# drift gate reading this box's REAL overlays — which on a box whose overlay declares
# a skill source is a leak that decides the assertion.
_OVERLAY_REGISTRY_BINDINGS = ("teatree.core.overlay_loader", "teatree.core.skill_sources")


def _pin_overlays(
    monkeypatch: pytest.MonkeyPatch,
    overlays: dict[str, object],
    *,
    settings: SimpleNamespace | None = None,
) -> None:
    for module in _OVERLAY_REGISTRY_BINDINGS:
        monkeypatch.setattr(f"{module}.get_all_overlays", lambda: overlays)
    effective = settings or SimpleNamespace(review_skill="", review_skill_alternates=[])
    monkeypatch.setattr("teatree.config.get_effective_settings", lambda _overlay_name: effective)


@pytest.fixture
def canonical_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The staged skill search dir wired as the sole canonical source (the test seam)."""
    skills = tmp_path / "skills"
    skills.mkdir()
    for loop_skill in LOOP_SKILLS.values():
        _seed_skill(skills, loop_skill)
    monkeypatch.setenv("T3_SKILL_SEARCH_DIRS", str(skills))
    return skills


class TestDispatchedSkillGaps:
    def test_stage_skill_with_no_installed_body_is_flagged(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The wiring incident: a phase dispatches a skill the box never got, the
        # loader warns into a log, and the stage runs without it.
        _seed_skill(canonical_dir, "spec-writer")
        dispatch = {"planning": ["spec-writer", "scenario-writer"]}
        _pin_overlays(monkeypatch, {"t3-alpha": _overlay(stage_skills=dispatch)})
        gaps = _dispatched_skill_gaps()
        assert len(gaps) == 1
        assert "scenario-writer" in gaps[0]
        assert "stage_skills[planning]" in gaps[0]
        assert "t3-alpha" in gaps[0]

    def test_fully_installed_dispatch_map_is_clean(self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("spec-writer", "scenario-writer", "teatree", "code-review"):
            _seed_skill(canonical_dir, name)
        _pin_overlays(
            monkeypatch,
            {
                "t3-alpha": _overlay(
                    stage_skills={"planning": ["spec-writer", "scenario-writer"], "testing": ["scenario-writer"]},
                    companion_skills=["teatree"],
                    pr_review_companion="code-review",
                )
            },
        )
        assert _dispatched_skill_gaps() == []

    def test_companion_and_review_companion_are_covered(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _pin_overlays(
            monkeypatch,
            {"t3-alpha": _overlay(companion_skills=["teatree"], pr_review_companion="code-review")},
        )
        gaps = _dispatched_skill_gaps()
        assert len(gaps) == 2
        assert any("companion_skills" in gap and "teatree" in gap for gap in gaps)
        assert any("pr_review_companion" in gap and "code-review" in gap for gap in gaps)

    def test_empty_review_companion_dispatches_nothing(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _pin_overlays(monkeypatch, {"t3-beta": _overlay(pr_review_companion="")})
        assert _dispatched_skill_gaps() == []

    def test_namespaced_dispatch_name_resolves(self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_skill(canonical_dir, "scenario-writer")
        _pin_overlays(monkeypatch, {"t3-alpha": _overlay(stage_skills={"testing": ["t3:scenario-writer"]})})
        assert _dispatched_skill_gaps() == []

    def test_every_registered_overlay_is_enumerated(self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _pin_overlays(
            monkeypatch,
            {
                "t3-alpha": _overlay(stage_skills={"planning": ["spec-writer"]}),
                "t3-beta": _overlay(companion_skills=["slack-formatting"]),
            },
        )
        gaps = _dispatched_skill_gaps()
        assert len(gaps) == 2
        assert any("t3-alpha" in gap for gap in gaps)
        assert any("t3-beta" in gap for gap in gaps)

    def test_runtime_loop_skill_uses_the_same_demand_enumeration(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shutil.rmtree(canonical_dir / "scanning-news")
        _pin_overlays(monkeypatch, {"t3-alpha": _overlay()})

        gaps = _dispatched_skill_gaps()

        assert len(gaps) == 1
        assert "scanning_news_skill" in gaps[0]
        assert "scanning-news" in gaps[0]


class TestCheckDispatchedOverlaySkills:
    def test_missing_dispatched_skill_fails_loud(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _pin_overlays(monkeypatch, {"t3-alpha": _overlay(stage_skills={"planning": ["spec-writer"]})})
        assert _check_dispatched_overlay_skills() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "spec-writer" in out

    def test_clean_dispatch_map_passes_silently(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed_skill(canonical_dir, "spec-writer")
        _pin_overlays(monkeypatch, {"t3-alpha": _overlay(stage_skills={"planning": ["spec-writer"]})})
        assert _check_dispatched_overlay_skills() is True
        assert "FAIL" not in capsys.readouterr().out

    def test_a_check_that_cannot_read_is_a_failure(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def _boom() -> dict[str, object]:
            msg = "overlay registry unreachable"
            raise RuntimeError(msg)

        monkeypatch.setattr("teatree.core.skill_sources.get_all_overlays", _boom)
        assert _check_dispatched_overlay_skills() is False
        assert "FAIL" in capsys.readouterr().out


@pytest.fixture
def source_clone(tmp_path: Path) -> Path:
    origin = make_git_repo(tmp_path / "origin")
    _seed_skill(origin, "python-backend")
    run_git(origin, "add", "-A")
    run_git(origin, "commit", "-q", "-m", "publish")
    run_git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "clone"))
    return tmp_path / "clone"


class TestCheckSkillSourceDrift:
    def test_stale_install_fails_and_names_the_skills(
        self,
        canonical_dir: Path,
        source_clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _seed_skill(canonical_dir, "python-backend", body="the old instructions")
        _pin_overlays(
            monkeypatch,
            {"t3-alpha": _overlay(skill_source_clones=[_source(source_clone)])},
        )
        assert _check_skill_source_drift() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "python-backend" in out
        assert "team/skills" in out

    def test_current_install_passes(
        self,
        canonical_dir: Path,
        source_clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _seed_skill(canonical_dir, "python-backend")
        _pin_overlays(
            monkeypatch,
            {"t3-alpha": _overlay(skill_source_clones=[_source(source_clone)])},
        )
        assert _check_skill_source_drift() is True
        assert "FAIL" not in capsys.readouterr().out

    def test_missing_clone_warns_without_failing_the_gate(
        self, canonical_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A deployed image has no clone: unverified must read as unverified, not
        # as a pass and not as a failure the operator cannot act on.
        _pin_overlays(
            monkeypatch,
            {
                "t3-alpha": _overlay(
                    skill_source_clones=[SkillSourceClone(label="team/skills", paths=[str(tmp_path / "nowhere")])]
                )
            },
        )
        assert _check_skill_source_drift() is True
        out = capsys.readouterr().out
        assert "WARN" in out
        assert "UNVERIFIED" in out

    def test_overlay_declaring_no_source_is_inert(
        self, canonical_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _pin_overlays(monkeypatch, {"t3-beta": _overlay()})
        assert _check_skill_source_drift() is True
        assert capsys.readouterr().out == ""

    def test_two_overlays_declaring_the_same_source_report_once(
        self,
        canonical_dir: Path,
        source_clone: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _seed_skill(canonical_dir, "python-backend", body="the old instructions")
        clone = _source(source_clone)
        _pin_overlays(
            monkeypatch,
            {
                "t3-alpha": _overlay(skill_source_clones=[clone]),
                "t3-gamma": _overlay(skill_source_clones=[clone]),
            },
        )
        assert _check_skill_source_drift() is False
        assert capsys.readouterr().out.count("FAIL") == 1

    def test_a_check_that_cannot_read_is_a_failure(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def _boom() -> dict[str, object]:
            msg = "overlay registry unreachable"
            raise RuntimeError(msg)

        for module in _OVERLAY_REGISTRY_BINDINGS:
            monkeypatch.setattr(f"{module}.get_all_overlays", _boom)
        assert _check_skill_source_drift() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "could not be checked" in out


def _write(root: Path, relative: str, text: str) -> None:
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_text(text, encoding="utf-8")


def _publish_skill(root: Path, directory: str, name: str, body: str = "reviewed") -> None:
    _write(root, f"{directory}/SKILL.md", f"---\nname: {name}\ndescription: d\n---\n\n{body}\n")


def _commit_all(repo: Path, message: str = "publish") -> str:
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message)
    return run_git(repo, "rev-parse", "HEAD")


def _clone(tmp_path: Path, origin: Path) -> Path:
    run_git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "clone"))
    return tmp_path / "clone"


def _declare(monkeypatch: pytest.MonkeyPatch, clone: Path, **overlay: object) -> None:
    _pin_overlays(monkeypatch, {"t3-alpha": _overlay(skill_source_clones=[_source(clone)], **overlay)})


def _pin_manifest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *specs: str) -> None:
    manifest = tmp_path / "apm.yml"
    entries = "".join(f"    - {spec}\n" for spec in specs)
    manifest.write_text(f"name: t/t\ndependencies:\n  apm:\n{entries}", encoding="utf-8")
    monkeypatch.setattr("teatree.skill_support.pin_shadow._running_code_manifest", lambda: manifest)


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    return make_git_repo(tmp_path / "origin")


class TestSkillSourceInstalledFrom:
    """The drift check judges each installed skill against the source it was installed from."""

    def test_install_identical_to_the_source_is_clean_when_core_owns_the_bare_name(
        self,
        tmp_path: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        install_root = tmp_path / "home" / ".agents" / "skills"
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.delenv("T3_SKILL_SEARCH_DIRS", raising=False)
        core_name = "workspace"
        assert (Path(__file__).resolve().parents[3] / "skills" / core_name / "SKILL.md").is_file()
        _publish_skill(origin, core_name, core_name, body="the outside source's version")
        _commit_all(origin)
        _publish_skill(install_root, core_name, core_name, body="the outside source's version")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is True
        reported = capsys.readouterr().out
        assert "FAIL" not in reported
        assert f"under a name core ships: {core_name}" in reported

    def test_published_skill_nobody_demanded_is_not_reported_absent(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "python-backend", "python-backend")
        _publish_skill(origin, "never-asked-for", "never-asked-for")
        _commit_all(origin)
        _seed_skill(canonical_dir, "python-backend")
        _declare(monkeypatch, _clone(tmp_path, origin), stage_skills={"coding": ["python-backend"]})

        assert _check_skill_source_drift() is True
        assert capsys.readouterr().out == ""

    def test_demanded_published_skill_that_is_not_installed_fails_and_is_named(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa")
        _commit_all(origin)
        _declare(monkeypatch, _clone(tmp_path, origin), companion_skills=["t3:QA"])

        assert _check_skill_source_drift() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "qa" in out

    def test_install_at_the_pinned_commit_is_clean_after_the_source_moved_on(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa", body="pinned version")
        pinned = _commit_all(origin)
        _publish_skill(origin, "qa", "qa", body="newer version")
        _commit_all(origin, "move on")
        _seed_skill(canonical_dir, "qa", body="pinned version")
        _pin_manifest(monkeypatch, tmp_path, f"owner/repo/qa#{pinned}")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is True
        assert capsys.readouterr().out == ""

    def test_one_byte_edit_of_a_pinned_install_fails_and_names_the_skill(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa", body="pinned version")
        pinned = _commit_all(origin)
        _publish_skill(origin, "qa", "qa", body="newer version")
        _commit_all(origin, "move on")
        _seed_skill(canonical_dir, "qa", body="pinned version!")
        _pin_manifest(monkeypatch, tmp_path, f"owner/repo/qa#{pinned}")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "qa" in out
        assert "pinned" in out

    def test_pinned_commit_missing_from_the_clone_is_unverified_not_a_verdict(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa", body="newest version")
        _commit_all(origin)
        _seed_skill(canonical_dir, "qa", body="newest version")
        _pin_manifest(monkeypatch, tmp_path, f"owner/repo/qa#{'a' * 40}")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is True
        out = capsys.readouterr().out
        assert "UNVERIFIED" in out
        assert "qa" in out
        assert "FAIL" not in out

    def test_one_byte_edit_behind_a_link_inside_the_skill_fails_and_names_it(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa")
        _write(origin, "shared/rules.md", "one rule\n")
        (origin / "qa" / "references").mkdir()
        (origin / "qa" / "references" / "rules.md").symlink_to("../../shared/rules.md")
        _commit_all(origin)
        _seed_skill(canonical_dir, "qa")
        _write(canonical_dir, "qa/references/rules.md", "one rule!\n")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "qa" in out

    def test_install_matching_the_bytes_behind_every_kind_of_link_is_clean(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "internal/acme-elite-review", "elite-review")
        _write(origin, "internal/acme-elite-review/references/rubric.md", "rubric\n")
        (origin / "elite-review").symlink_to("internal/acme-elite-review")
        _publish_skill(origin, "qa", "qa")
        _write(origin, "shared/rules.md", "one rule\n")
        (origin / "qa" / "references").mkdir()
        (origin / "qa" / "references" / "rules.md").symlink_to("../../shared/rules.md")
        _commit_all(origin)
        _seed_skill(canonical_dir, "elite-review")
        _write(canonical_dir, "elite-review/references/rubric.md", "rubric\n")
        _seed_skill(canonical_dir, "qa")
        _write(canonical_dir, "qa/references/rules.md", "one rule\n")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is True
        assert capsys.readouterr().out == ""

    def test_link_leaving_the_repo_makes_only_its_skill_unverified(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa")
        _publish_skill(origin, "python-backend", "python-backend")
        (origin / "qa" / "outside.md").symlink_to("/etc/hostname")
        _commit_all(origin)
        _seed_skill(canonical_dir, "qa")
        _seed_skill(canonical_dir, "python-backend")
        _declare(monkeypatch, _clone(tmp_path, origin))

        assert _check_skill_source_drift() is True
        out = capsys.readouterr().out
        assert "UNVERIFIED" in out
        assert "qa" in out
        assert "python-backend" not in out

    def test_verdicts_need_no_remote_and_no_fetch(
        self,
        tmp_path: Path,
        canonical_dir: Path,
        origin: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _publish_skill(origin, "qa", "qa", body="reviewed")
        _commit_all(origin)
        _seed_skill(canonical_dir, "qa", body="stale")
        clone = _clone(tmp_path, origin)
        shutil.rmtree(origin)
        _declare(monkeypatch, clone)

        assert _check_skill_source_drift() is False
        assert "qa" in capsys.readouterr().out
