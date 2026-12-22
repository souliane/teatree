"""The overlays' declared skill sources, read once for both the gate and the install.

The declaration lives on the overlay (``OverlayConfig.skill_source_clones``), which is
domain state; acting on it — measuring drift, installing what it publishes — is platform
work. This module is the one place the two meet, so an overlay that declares a source
gets it BOTH measured and provisioned, with no second list to keep in step.

A source that names a ``url`` has one more candidate path, a checkout teatree keeps in
its own data dir: the install clones it there when no declared path holds a clone, and
fetches whichever checkout it reads. The drift gate reads the same paths and fetches nothing.
"""

import re
import shlex
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from teatree.core.modelkit.phases import SUBAGENT_BY_PHASE
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.worktree.clone_provision import CloneRefusedError, clone_or_refuse, fetch_or_refuse
from teatree.paths import data_dir_root
from teatree.provisioning.skill_clone_install import (
    CloneInstall,
    InstallPolicy,
    install_published_skills,
    remove_shadowing_copies,
)
from teatree.provisioning.skill_drift import SkillDriftGate, SkillSourceClone, first_existing_clone
from teatree.skill_support.agent_declarations import declared_skills_for_agent
from teatree.skill_support.demands import SkillDemand, enumerate_skill_demands, skill_demand_names
from teatree.skill_support.index import install_roots
from teatree.skill_support.installed_folder import installed_skills_root, removed_copies_record
from teatree.skill_support.loading import SkillLoadingPolicy
from teatree.skill_support.pin_shadow import declared_pin_specs
from teatree.skill_support.ref_validator import core_skill_names
from teatree.utils.git_read_lane import GitHubReadLane
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.mounted_secrets import (
    SKILL_SOURCE_KEY_ID,
    SKILL_SOURCE_KNOWN_HOSTS_ID,
    mount_directory,
    mounted_payload,
)

#: A skill repository is small; the boot step this runs in allows ten minutes for every source together.
SOURCE_FETCH_TIMEOUT_SECONDS = 180
_SSH_ADDRESS = re.compile(r"^(?:ssh://|[\w.-]+@[\w.-]+:)")
_KEY_IDS = (SKILL_SOURCE_KEY_ID, SKILL_SOURCE_KNOWN_HOSTS_ID)


def _checkout_name(clone: SkillSourceClone) -> str:
    """The label, else the repository name, plus a digest of the url: a changed url is a new checkout."""
    name = (clone.label or clone.url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]).replace("/", "-")
    return f"{name}-{sha256(clone.url.encode()).hexdigest()[:8]}"


def _kept_checkouts() -> Path:
    return data_dir_root() / "skill-sources" / "checkouts"


def declared_skill_sources() -> list[SkillSourceClone]:
    """Every registered overlay's declared skill-source clones, deduped."""
    sources: dict[tuple[str, tuple[str, ...], str, str, bool], SkillSourceClone] = {}
    for overlay in get_all_overlays().values():
        for clone in overlay.config.skill_source_clones:
            kept = [str(_kept_checkouts() / _checkout_name(clone))] if clone.url else []
            declared = clone.model_copy(update={"paths": [*clone.paths, *kept]}) if kept else clone
            sources[clone.label, tuple(clone.paths), clone.ref, clone.url, clone.all_skills] = declared
    return list(sources.values())


@contextmanager
def _mounted_key_env() -> Iterator[dict[str, str]]:
    """Git's env for the mounted key, copied where only this process reads it, as ssh demands of a private key."""
    with tempfile.TemporaryDirectory(prefix="skill-source-key-") as private:
        key, hosts = Path(private) / "identity", Path(private) / "known_hosts"
        for path, secret in zip((key, hosts), _KEY_IDS, strict=True):
            path.touch(mode=0o600)
            path.write_text(mounted_payload(secret) or "", encoding="utf-8")
        ssh = ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"]
        ssh += ["-o", f"UserKnownHostsFile={hosts}", "-o", "StrictHostKeyChecking=yes"]
        yield git_env_non_interactive() | {"GIT_SSH_COMMAND": shlex.join(ssh)}


def _clone_or_fetch(clone: SkillSourceClone, name: str, env: dict[str, str] | None) -> None:
    if checkout := first_existing_clone(clone.paths):
        fetch_or_refuse(checkout, name, clone.url, env=env, timeout=SOURCE_FETCH_TIMEOUT_SECONDS)
        return
    # The read lane, which logs a private GitHub source in read-only, is given only to a clone with no env.
    if env is None and not GitHubReadLane.admits(clone.url):
        env = git_env_non_interactive()
    clone_or_refuse(_kept_checkouts(), name, clone.url, env=env, timeout=SOURCE_FETCH_TIMEOUT_SECONDS)


def _fetch_source(clone: SkillSourceClone) -> str:
    """Clone or fetch a source that names a ``url``; why it could not, else empty."""
    if not clone.url:
        return ""
    name = _checkout_name(clone)
    try:
        if not (_SSH_ADDRESS.match(clone.url) and mount_directory()):
            _clone_or_fetch(clone, name, None)
        elif missing := [secret for secret in _KEY_IDS if not mounted_payload(secret)]:
            return f"{name} is reached over SSH with the read-only key this venue does not mount: {', '.join(missing)}"
        else:
            with _mounted_key_env() as env:
                _clone_or_fetch(clone, name, env)
    except CloneRefusedError as refused:
        return str(refused)
    return ""


def skill_demands_by_overlay() -> dict[str, tuple[SkillDemand, ...]]:
    from teatree.config import get_effective_settings

    demands: dict[str, tuple[SkillDemand, ...]] = {}
    for overlay_name, overlay in get_all_overlays().items():
        demands[overlay_name] = enumerate_skill_demands(overlay.config, get_effective_settings(overlay_name))
    return demands


def demanded_skill_names() -> tuple[str, ...]:
    demands = [demand for overlay_demands in skill_demands_by_overlay().values() for demand in overlay_demands]
    phase_agents = {
        phase: agent.removeprefix("t3:")
        for (_role, phase), agent in SUBAGENT_BY_PHASE.items()
        if agent.startswith("t3:")
    }
    for phase, agent in sorted(phase_agents.items()):
        agent_skills = declared_skills_for_agent(agent)
        required = agent_skills or [SkillLoadingPolicy.lifecycle_for_phase(phase)]
        demands.extend(SkillDemand(f"agent[{phase}]", skill) for skill in required if skill)
    return skill_demand_names(demands)


def source_drift_gate(
    *, search_dirs: Sequence[Path], demanded: Iterable[str], manifest: Path | None = None
) -> SkillDriftGate:
    return SkillDriftGate(
        search_dirs=search_dirs, pins=declared_pin_specs(manifest), core=core_skill_names(), demanded=demanded
    )


def install_declared_sources(*, cache_root: Path, demand_names: set[str], manifest: Path) -> list[CloneInstall]:
    """Install every declared source's demanded skills, then measure each install against its ref and the apm pins."""
    policy = InstallPolicy(declared_pin_specs(manifest), core_skill_names())
    gate = source_drift_gate(search_dirs=install_roots(), demanded=demand_names, manifest=manifest)
    harness_roots = [root for root in install_roots() if root != installed_skills_root()]
    outcomes: list[CloneInstall] = []
    for clone in declared_skill_sources():
        refused = _fetch_source(clone)
        outcome = install_published_skills(
            clone,
            cache_root=cache_root,
            destination=installed_skills_root(),
            demand_names=demand_names,
            policy=policy,
        )
        outcome = remove_shadowing_copies(replace(outcome, fetch_error=refused) if refused else outcome, harness_roots)
        outcomes.append(outcome.with_drift(gate.measure(clone)))
    removed = [path for outcome in outcomes for path in outcome.removed]
    record = removed_copies_record()
    if removed:
        record.write_text("".join(f"{path}\n" for path in removed), encoding="utf-8")
    else:
        record.unlink(missing_ok=True)
    return outcomes
