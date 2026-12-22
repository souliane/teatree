"""The dispatch map and the provisioning surface must not drift apart.

The overlay names the skills every ticket loads (``stage_skills``,
``pr_review_companion``) and, separately, names where those
skills are published (``skill_source_clones``). Nothing connected the two: setup
provisioned only what the manifest listed, so the overlay could gate on skills its
own provisioning never installed — and an unresolvable dispatch loads nothing and
continues, which is why it went unnoticed through several tickets.

Two separable claims, so two classes:

* :class:`TestDeclaredSourceSkillsInstall` pins the install edge itself, hermetically:
  a real git clone, a real export, and the bytes put in teatree's own folder, which no
  agent harness discovers. Including the property that made linking at the clone
  wrong — the install must serve the reviewed ref, not whatever the working tree
  happens to hold — and that a copy whose bytes differ from that ref is never put in place.
* :class:`TestSetupProvisionsFromDeclaredSources` pins the WIRING at the seam that was
  broken: the skill stage ``t3 setup`` runs must install from every declared source,
  for every name the dispatch map actually uses. Run against the pre-fix code it is
  red, because no code path installed from that declaration at all.

What no test here can prove is that the real publishing repo still publishes a given
name — that needs the clone, which lives on the box, not in CI. ``t3 doctor check``'s
skill-supply gate is the surface that answers it, and it FAILs loudly where it runs.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from teatree.agents.skill_injection import _read_skill_contents
from teatree.cli.doctor import checks_skill_supply
from teatree.core import skill_sources
from teatree.core.overlay import OverlayConfig
from teatree.core.skill_sources import install_declared_sources
from teatree.provisioning.skill_clone_install import CloneInstall, InstallPolicy, install_published_skills
from teatree.provisioning.skill_drift import SkillSourceClone
from teatree.seam_default.overlay_settings import SOURCE_PUBLISHED_SKILLS, STAGE_SKILLS
from teatree.skill_support.installed_folder import installed_skills_root
from tests._git_repo import run_git

#: A review companion an instance declares; the built-in default declares none.
INSTANCE_REVIEW_COMPANION = "review-bar"
#: Every skill the overlay dispatches that a source repo — not the plugin — publishes. An empty name is no skill.
SOURCE_PUBLISHED_DISPATCHES = sorted(
    {
        *(skill for skills in STAGE_SKILLS.values() for skill in skills if skill in SOURCE_PUBLISHED_SKILLS),
        str(OverlayConfig.model_fields["pr_review_companion"].default),
        INSTANCE_REVIEW_COMPANION,
    }
    - {""}
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)


def _publish(repo: Path, directory: str, name: str, body: str = "published body") -> None:
    skill = repo / directory
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: probe\n---\n\n{body}\n", encoding="utf-8")


def _source_and_clone(tmp_path: Path, published: dict[str, str]) -> Path:
    """A published-skills repo plus a clone of it; returns the clone path.

    A clone rather than a bare repo because the reviewed ref resolves through
    ``origin/HEAD`` — the shape every real skill-source clone has.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@e.st")
    _git(origin, "config", "user.name", "t")
    for directory, name in published.items():
        _publish(origin, directory, name)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "publish")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], capture_output=True, text=True, check=True)
    return clone


def _install(clone: Path, tmp_path: Path, demand: set[str]) -> CloneInstall:
    return install_published_skills(
        SkillSourceClone(label="probe/source", paths=[str(clone)]),
        cache_root=tmp_path / "cache",
        destination=tmp_path / "installed",
        demand_names=demand,
        policy=InstallPolicy(),
    )


def _installed_body(tmp_path: Path, name: str) -> str:
    return (tmp_path / "installed" / name / "SKILL.md").read_text(encoding="utf-8")


class TestDeclaredSourceSkillsInstall:
    """The install edge: a declared source clone becomes loadable skills."""

    def test_publishes_under_the_declared_name_at_any_depth(self, tmp_path: Path) -> None:
        clone = _source_and_clone(tmp_path, {"alpha": "alpha-skill", "internal/nested": "beta-skill"})

        outcome = _install(clone, tmp_path, {"alpha-skill", "beta-skill"})

        assert (outcome.installed, outcome.verified) == (("alpha-skill", "beta-skill"), True)
        assert "name: beta-skill" in _installed_body(tmp_path, "beta-skill")

    def test_serves_the_reviewed_ref_not_the_working_tree(self, tmp_path: Path) -> None:
        clone = _source_and_clone(tmp_path, {"alpha": "alpha-skill"})
        _publish(clone, "alpha", "alpha-skill", body="uncommitted work in progress")

        _install(clone, tmp_path, {"alpha-skill"})

        assert "published body" in _installed_body(tmp_path, "alpha-skill")
        assert "work in progress" not in _installed_body(tmp_path, "alpha-skill")

    def test_second_run_installs_nothing(self, tmp_path: Path) -> None:
        clone = _source_and_clone(tmp_path, {"alpha": "alpha-skill"})
        _install(clone, tmp_path, {"alpha-skill"})

        repeat = _install(clone, tmp_path, {"alpha-skill"})

        assert (repeat.installed, repeat.already_loadable) == ((), ("alpha-skill",))

    def test_stages_beside_the_destination_and_leaves_no_partial(self, tmp_path: Path) -> None:
        """Staging happens beside the destination, never in a system temp dir.

        A data dir on a different filesystem makes the final rename raise
        ``Invalid cross-device link`` — which is how the container hit it.
        """
        clone = _source_and_clone(tmp_path, {"alpha": "alpha-skill"})

        _install(clone, tmp_path, {"alpha-skill"})

        for folder in (tmp_path / "cache", tmp_path / "installed"):
            assert not [entry for entry in folder.iterdir() if ".partial." in entry.name]
        export = next(entry for entry in (tmp_path / "cache").iterdir())
        assert (export / ".teatree-export-ref").is_file()
        assert not (export / "source.tar").exists()

    def test_a_copy_whose_bytes_differ_from_the_reviewed_ref_is_never_put_in_place(self, tmp_path: Path) -> None:
        clone = _source_and_clone(tmp_path, {"alpha": "alpha-skill"})
        _install(clone, tmp_path, {"alpha-skill"})
        export = next(entry for entry in (tmp_path / "cache").iterdir())
        (export / "alpha" / "SKILL.md").write_text("---\nname: alpha-skill\n---\n\nchanged after export\n")
        shutil.rmtree(tmp_path / "installed" / "alpha-skill")

        outcome = _install(clone, tmp_path, {"alpha-skill"})

        assert outcome.installed == ()
        assert not outcome.verified
        assert [name for name, _why in outcome.unverified] == ["alpha-skill"]
        assert not (tmp_path / "installed" / "alpha-skill").exists()
        assert "alpha-skill from probe/source" in outcome.render()

    def test_an_unreachable_source_reports_rather_than_raises(self, tmp_path: Path) -> None:
        outcome = _install(tmp_path / "nowhere", tmp_path, {"alpha-skill"})

        assert outcome.unavailable
        assert outcome.installed == ()


def _declare(monkeypatch: pytest.MonkeyPatch, clone: Path) -> None:
    monkeypatch.setattr(
        skill_sources,
        "declared_skill_sources",
        lambda: [SkillSourceClone(label="probe/source", paths=[str(clone)])],
    )


class TestSetupProvisionsFromDeclaredSources:
    """The wiring: the setup skill stage installs from what the overlays declare."""

    @pytest.mark.parametrize("dispatched", SOURCE_PUBLISHED_DISPATCHES)
    def test_a_dispatched_name_its_source_publishes_is_installed_out_of_discovery_and_embedded(
        self,
        dispatched: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _declare(monkeypatch, _source_and_clone(tmp_path, {dispatched: dispatched}))

        outcomes = install_declared_sources(
            cache_root=tmp_path / "cache", demand_names={dispatched}, manifest=REPO_ROOT / "apm.yml"
        )

        assert [(outcome.installed, outcome.verified) for outcome in outcomes] == [((dispatched,), True)]
        assert (installed_skills_root() / dispatched / "SKILL.md").is_file()
        assert not (Path.home() / ".claude" / "skills" / dispatched).exists()
        assert f"--- SKILL: {dispatched} ---" in _read_skill_contents([dispatched])
        assert "published body" in _read_skill_contents([dispatched])

    def test_an_apm_pinned_copy_whose_bytes_differ_from_the_pinned_commit_is_unverified(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = _source_and_clone(tmp_path, {"pinned": "pinned"})
        _declare(monkeypatch, clone)
        commit = run_git(clone, "rev-parse", "HEAD")
        manifest = tmp_path / "apm.yml"
        manifest.write_text(f"dependencies:\n  apm:\n    - probe/source/pinned#{commit}\n", encoding="utf-8")
        harness_copy = Path.home() / ".claude" / "skills" / "pinned" / "SKILL.md"
        harness_copy.parent.mkdir(parents=True)
        harness_copy.write_text("---\nname: pinned\ndescription: probe\n---\n\npublished body\n")

        [matching] = install_declared_sources(cache_root=tmp_path / "cache", demand_names={"pinned"}, manifest=manifest)
        harness_copy.write_text("---\nname: pinned\n---\n\nedited on the box\n")
        [edited] = install_declared_sources(cache_root=tmp_path / "cache", demand_names={"pinned"}, manifest=manifest)

        assert (matching.refused_pins, matching.verified) == ((f"probe/source/pinned#{commit}",), True)
        assert edited.unverified == (("pinned", "its installed copy does not match the commit apm.yml pins"),)
        assert not (installed_skills_root() / "pinned").exists()

    def test_an_older_harness_copy_of_a_source_skill_is_removed_and_another_skill_there_stays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _declare(monkeypatch, _source_and_clone(tmp_path, {"alpha": "alpha-skill"}))
        harness = Path.home() / ".claude" / "skills"
        (harness / "alpha-skill").mkdir(parents=True)
        (harness / "alpha-skill" / "SKILL.md").write_text("---\nname: alpha-skill\n---\n\nan earlier install\n")
        (harness / "my-own-skill").mkdir()
        (harness / "my-own-skill" / "SKILL.md").write_text("---\nname: my-own-skill\n---\n\nmine\n")

        [outcome] = install_declared_sources(
            cache_root=tmp_path / "cache", demand_names={"alpha-skill"}, manifest=REPO_ROOT / "apm.yml"
        )
        shown = checks_skill_supply._removed_copy_lines()
        [again] = install_declared_sources(
            cache_root=tmp_path / "cache", demand_names={"alpha-skill"}, manifest=REPO_ROOT / "apm.yml"
        )

        assert (outcome.installed, outcome.removed, outcome.verified) == (
            ("alpha-skill",),
            (str(harness / "alpha-skill"),),
            True,
        )
        assert f"Removed the older copy at {harness / 'alpha-skill'}" in outcome.render()
        assert [str(harness / "alpha-skill") in line for line in shown] == [True]
        assert sorted(entry.name for entry in harness.iterdir()) == ["my-own-skill"]
        assert (again.removed, checks_skill_supply._removed_copy_lines()) == ((), [])

    def test_an_older_copy_reached_through_a_link_is_left_alone_and_reported_when_it_differs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _declare(monkeypatch, _source_and_clone(tmp_path, {"alpha": "alpha-skill"}))
        elsewhere = tmp_path / "elsewhere" / "alpha-skill"
        elsewhere.mkdir(parents=True)
        (elsewhere / "SKILL.md").write_text("---\nname: alpha-skill\n---\n\nan earlier install\n")
        linked = Path.home() / ".claude" / "skills" / "alpha-skill"
        linked.parent.mkdir(parents=True)
        linked.symlink_to(elsewhere)

        [outcome] = install_declared_sources(
            cache_root=tmp_path / "cache", demand_names={"alpha-skill"}, manifest=REPO_ROOT / "apm.yml"
        )

        assert (outcome.installed, outcome.removed) == (("alpha-skill",), ())
        assert linked.is_symlink()
        assert (elsewhere / "SKILL.md").is_file()
        assert outcome.unverified == (
            ("alpha-skill", f"an older copy at {linked} differs from it and a harness still loads it"),
        )
