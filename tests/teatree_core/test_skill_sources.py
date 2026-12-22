import os
import subprocess
from itertools import starmap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from teatree.core import skill_sources
from teatree.core.overlay import OverlayConfig
from teatree.provisioning.skill_clone_install import CloneInstall, InstallPolicy
from teatree.provisioning.skill_drift import SkillSourceClone
from teatree.skill_support.demands import LOOP_SKILLS, SkillDemand
from teatree.skill_support.installed_folder import installed_skills_root
from teatree.utils.git_read_lane import ISOLATED_CONFIG, GitHubReadLane
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING, SKILL_SOURCE_KEY_ID, SKILL_SOURCE_KNOWN_HOSTS_ID
from tests._git_repo import make_git_repo, run_git


def test_overlay_demands_use_each_overlays_effective_runtime_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = SimpleNamespace(
        config=SimpleNamespace(
            stage_skills={"coding": ["python-backend"]},
            companion_skills=[],
            pr_review_companion="",
        )
    )
    seen: list[str] = []
    monkeypatch.setattr(skill_sources, "get_all_overlays", lambda: {"t3-acme": overlay})

    def settings_for(overlay_name: str) -> SimpleNamespace:
        seen.append(overlay_name)
        return SimpleNamespace(review_skill="python-review", review_skill_alternates=[])

    monkeypatch.setattr("teatree.config.get_effective_settings", settings_for)

    assert skill_sources.skill_demands_by_overlay() == {
        "t3-acme": (
            SkillDemand("stage_skills[coding]", "python-backend"),
            SkillDemand("review_skill", "python-review"),
            *starmap(SkillDemand, LOOP_SKILLS.items()),
        )
    }
    assert seen == ["t3-acme"]
    assert {"python-backend", "python-review"}.issubset(skill_sources.demanded_skill_names())


def test_dispatchable_agent_declarations_are_mandatory_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_sources, "skill_demands_by_overlay", dict)
    monkeypatch.setattr(skill_sources, "SUBAGENT_BY_PHASE", {("author", "coding"): "t3:coder"})
    monkeypatch.setattr(
        skill_sources, "declared_skills_for_agent", lambda agent: ["agent-only"] if agent == "coder" else []
    )

    assert "agent-only" in skill_sources.demanded_skill_names()


def test_dispatch_phase_without_declaration_requires_runtime_lifecycle_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_sources, "skill_demands_by_overlay", dict)
    monkeypatch.setattr(skill_sources, "SUBAGENT_BY_PHASE", {("author", "coding"): "t3:coder"})
    monkeypatch.setattr(skill_sources, "declared_skills_for_agent", lambda _agent: [])

    assert "code" in skill_sources.demanded_skill_names()


def test_declared_source_install_receives_demands_and_installs_into_teatrees_own_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone = SkillSourceClone(label="team/skills")
    monkeypatch.setattr(skill_sources, "declared_skill_sources", lambda: [clone])
    seen: list[object] = []

    def install(source: SkillSourceClone, **kwargs: object) -> CloneInstall:
        seen.append((source, kwargs))
        return CloneInstall(label=source.label)

    monkeypatch.setattr(skill_sources, "install_published_skills", install)
    monkeypatch.setattr(skill_sources, "core_skill_names", lambda: frozenset({"workspace"}))

    manifest = tmp_path / "apm.yml"
    manifest.write_text("dependencies:\n  apm:\n    - team/skills/python-backend#abc\n", encoding="utf-8")

    result = skill_sources.install_declared_sources(
        cache_root=tmp_path,
        demand_names={"python-backend"},
        manifest=manifest,
    )

    assert result == [CloneInstall(label="team/skills")]
    assert seen == [
        (
            clone,
            {
                "cache_root": tmp_path,
                "destination": installed_skills_root(),
                "demand_names": {"python-backend"},
                "policy": InstallPolicy(
                    {"python-backend": "team/skills/python-backend#abc"},
                    frozenset({"workspace"}),
                ),
            },
        )
    ]


class _InstalledBodies:
    """The ``SKILL.md`` text of every skill an install put in teatree's installed-skills folder."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def read(self, outcome: CloneInstall) -> CloneInstall:
        self.seen.extend(
            (installed_skills_root() / name / "SKILL.md").read_text(encoding="utf-8") for name in outcome.installed
        )
        return outcome


def _publish(repo: Path, body: str) -> None:
    skill = repo / "skills" / "alpha" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(f"---\nname: alpha\n---\n{body}\n", encoding="utf-8")
    run_git(repo, "add", "skills")
    run_git(repo, "commit", "-q", "-m", body)


@pytest.fixture
def published_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    remote = make_git_repo(tmp_path / "remote")
    _publish(remote, "first")
    declared = SkillSourceClone(label="team-skills", url=str(remote))
    overlay = SimpleNamespace(config=SimpleNamespace(skill_source_clones=[declared]))
    monkeypatch.setattr(skill_sources, "get_all_overlays", lambda: {"t3-acme": overlay})
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
    return remote


def _install(tmp_path: Path, cli: _InstalledBodies) -> CloneInstall:
    manifest = tmp_path / "apm.yml"
    manifest.write_text("dependencies:\n  apm: []\n", encoding="utf-8")
    [outcome] = skill_sources.install_declared_sources(
        cache_root=tmp_path / "cache", demand_names={"alpha"}, manifest=manifest
    )
    return cli.read(outcome)


@pytest.mark.usefixtures("published_remote")
def test_a_source_with_a_url_is_cloned_and_its_skill_installed(tmp_path: Path) -> None:
    cli = _InstalledBodies()

    outcome = _install(tmp_path, cli)

    assert (outcome.installed, outcome.verified) == (("alpha",), True)
    assert "first" in cli.seen[0]


@pytest.mark.parametrize(("all_skills", "installed"), [(False, ()), (True, ("alpha",))])
def test_a_source_installs_what_nothing_demands_only_when_it_says_all_skills(
    tmp_path: Path, published_remote: Path, monkeypatch: pytest.MonkeyPatch, *, all_skills: bool, installed: tuple
) -> None:
    declared = SkillSourceClone(label="team-skills", url=str(published_remote), all_skills=all_skills)
    overlay = SimpleNamespace(config=SimpleNamespace(skill_source_clones=[declared]))
    monkeypatch.setattr(skill_sources, "get_all_overlays", lambda: {"t3-acme": overlay})
    manifest = tmp_path / "apm.yml"
    manifest.write_text("dependencies:\n  apm: []\n", encoding="utf-8")

    [outcome] = skill_sources.install_declared_sources(
        cache_root=tmp_path / "cache", demand_names=set(), manifest=manifest
    )

    assert outcome.installed == installed


def test_the_next_install_takes_what_the_url_holds_now(tmp_path: Path, published_remote: Path) -> None:
    cli = _InstalledBodies()
    _install(tmp_path, cli)
    _publish(published_remote, "second")

    _install(tmp_path, cli)

    assert "second" in cli.seen[-1]


@pytest.mark.usefixtures("published_remote")
def test_a_changed_url_is_read_from_the_new_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _InstalledBodies()
    _install(tmp_path, cli)
    moved_to = make_git_repo(tmp_path / "other")
    _publish(moved_to, "elsewhere")
    declared = SkillSourceClone(label="team-skills", url=str(moved_to))
    overlay = SimpleNamespace(config=SimpleNamespace(skill_source_clones=[declared]))
    monkeypatch.setattr(skill_sources, "get_all_overlays", lambda: {"t3-acme": overlay})

    _install(tmp_path, cli)

    assert "elsewhere" in cli.seen[-1]


def test_reading_the_declared_sources_writes_nothing(tmp_path: Path, published_remote: Path) -> None:
    [declared] = skill_sources.declared_skill_sources()

    assert declared.url == str(published_remote)
    assert declared.paths
    assert not (tmp_path / "data").exists()


def test_an_unreachable_url_keeps_the_checkout_held_and_says_why(tmp_path: Path, published_remote: Path) -> None:
    cli = _InstalledBodies()
    _install(tmp_path, cli)
    published_remote.rename(tmp_path / "moved")

    outcome = _install(tmp_path, cli)

    assert outcome.already_loadable == ("alpha",)
    assert "fetch of team-skills" in outcome.fetch_error
    assert "could not be fetched" in outcome.render()


def test_an_unreachable_url_with_no_checkout_installs_nothing_and_says_why(
    tmp_path: Path, published_remote: Path
) -> None:
    published_remote.rename(tmp_path / "moved")
    cli = _InstalledBodies()

    outcome = _install(tmp_path, cli)

    assert outcome.unavailable
    assert "clone of team-skills" in outcome.fetch_error
    assert cli.seen == []


@pytest.mark.parametrize(
    "url",
    ["https://someone:placeholder@example.com/team/skills.git", "https://placeholder@example.com/team/skills", "-q"],
)
def test_a_url_carrying_a_credential_or_an_option_is_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        SkillSourceClone(label="team-skills", url=url)


def test_a_registry_row_declares_a_url_source() -> None:
    config = OverlayConfig()

    config.skill_source_clones = [{"label": "team-skills", "url": "git@example.com:team/skills.git"}]

    assert config.skill_source_clones == [SkillSourceClone(label="team-skills", url="git@example.com:team/skills.git")]


class _GitHubThroughTheReadLane:
    """Runs each git call against a local remote once it has checked the call carries the read lane."""

    def __init__(self, url: str, remote: Path) -> None:
        self.url, self.remote, self.laned = url, remote, []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        lane, env = GitHubReadLane().options(), kwargs["env"]
        start = argv.index(lane[0]) if lane[0] in argv else len(argv)
        self.laned.append(argv[start : start + len(lane)] == lane and ISOLATED_CONFIG.items() <= dict(env).items())
        plain = [str(self.remote) if arg == self.url else arg for arg in argv[:start] + argv[start + len(lane) :]]
        return subprocess.run(plain, capture_output=True, text=True, check=False, timeout=60)


def test_a_private_github_source_is_cloned_and_refreshed_in_the_read_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = make_git_repo(tmp_path / "remote")
    _publish(remote, "first")
    url = "https://github.com/acme/skills.git"
    overlay = SimpleNamespace(config=SimpleNamespace(skill_source_clones=[SkillSourceClone(label="team", url=url)]))
    monkeypatch.setattr(skill_sources, "get_all_overlays", lambda: {"t3-acme": overlay})
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
    github, cli = _GitHubThroughTheReadLane(url, remote), _InstalledBodies()

    with patch("teatree.core.worktree.clone_provision.run_allowed_to_fail", side_effect=github):
        _install(tmp_path, cli)
        _publish(remote, "second")
        _install(tmp_path, cli)

    assert (github.laned, "first" in cli.seen[0], "second" in cli.seen[-1]) == ([True, True], True, True)


# Stands in for ssh as git runs it: it checks the key and the pinned host file the fetch names, logs them, then serves
# the repository path from the remote command with the local git, as the far side would.
_SSH = """#!/bin/sh
key="" hosts=""
while [ "$#" -gt 2 ]; do
    case "$1" in
    -i) key="$2"; shift 2 ;;
    -o) case "$2" in UserKnownHostsFile=*) hosts="${2#UserKnownHostsFile=}" ;; esac; shift 2 ;;
    -p) shift 2 ;;
    *) shift ;;
    esac
done
[ -f "$key" ] && [ -f "$hosts" ] || { echo "Permission denied (publickey)." >&2; exit 255; }
printf '%s %s %s\\n' "$key" "$(stat -c %a "$key" 2>/dev/null || stat -f %Lp "$key")" "$hosts" >>"$SSH_LOG"
command="$2"
exec sh -c "git ${command#git-}"
"""


@pytest.fixture
def mounted(tmp_path: Path, published_remote: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "ssh").write_text(_SSH, encoding="utf-8")
    (tools / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SSH_LOG", str(tmp_path / "ssh.log"))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setenv(MOUNT_DIR_SETTING, str(secrets))
    declared = SkillSourceClone(label="team-skills", url=f"ssh://git@source.invalid{published_remote}")
    overlay = SimpleNamespace(config=SimpleNamespace(skill_source_clones=[declared]))
    monkeypatch.setattr(skill_sources, "get_all_overlays", lambda: {"t3-acme": overlay})
    return secrets


def test_a_private_source_is_cloned_and_refreshed_over_ssh_with_the_mounted_read_only_key_alone(
    tmp_path: Path, mounted: Path, published_remote: Path
) -> None:
    (mounted / SKILL_SOURCE_KEY_ID).write_text("not-a-real-private-key\n", encoding="utf-8")
    (mounted / SKILL_SOURCE_KEY_ID).chmod(0o440)
    (mounted / SKILL_SOURCE_KNOWN_HOSTS_ID).write_text("source.invalid ssh-ed25519 AAAA\n", encoding="utf-8")
    cli = _InstalledBodies()
    _install(tmp_path, cli)
    _publish(published_remote, "second")

    outcome = _install(tmp_path, cli)

    assert (outcome.installed, outcome.fetch_error, "second" in cli.seen[-1]) == (("alpha",), "", True)
    used = [line.split() for line in (tmp_path / "ssh.log").read_text(encoding="utf-8").splitlines()]
    assert [mode for _key, mode, _hosts in used] == ["600"] * 2
    assert not any(
        Path(path).exists() or Path(path).is_relative_to(mounted) for key, _, hosts in used for path in (key, hosts)
    )


def test_a_private_source_whose_key_is_not_mounted_is_refused_naming_what_is_missing(
    tmp_path: Path, mounted: Path
) -> None:
    (mounted / SKILL_SOURCE_KNOWN_HOSTS_ID).write_text("source.invalid ssh-ed25519 AAAA\n", encoding="utf-8")

    outcome = _install(tmp_path, _InstalledBodies())

    assert outcome.unavailable
    assert SKILL_SOURCE_KEY_ID in outcome.fetch_error
    assert not (tmp_path / "ssh.log").exists()
