"""The init role's `agent-home` stage: the agent home every boot wires, one named step each, mandatory or optional.

The `skills/ready` marker is removed first and written last, so a failed mandatory step leaves none and the worker
refuses to start; an optional step that fails only warns and is retried by the next boot.
"""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from teatree.boot.init_step_limits import AgentStepRefusedError, AgentStepSkippedError
from teatree.cli.doctor import agent_skill_dirs
from teatree.cli.setup.clone import find_main_clone
from teatree.cli.setup.command import (
    _assess_dispatched_skills,
    _refresh_skill_inventory,
    _sync_runtime_skill_links,
    provision_declared_notion_routing,
)
from teatree.cli.setup.mandated_skills import MandatedSkillProvisioner
from teatree.cli.setup.plugin_registrar import PluginRegistrar, PyrightPluginRegistrar, write_factory_hooks
from teatree.cli.setup.skill_linker import CORE_EXCLUDED_SKILLS
from teatree.cli.setup.skill_pin_audit import SkillPinAuditor
from teatree.cli.slack.dm_provisioning import provision_all_overlay_dm_channels
from teatree.config import clone_root
from teatree.core.skill_sources import demanded_skill_names, install_declared_sources
from teatree.deploy_layout import HEADLESS_SETTINGS_TEMPLATE
from teatree.llm.claude_settings_template import FACTORY_HOOKS_RELATIVE, attribution_settings
from teatree.path_helpers import get_data_dir
from teatree.provisioning.skill_clone_install import CloneInstall
from teatree.provisioning.skill_pin import default_record_path
from teatree.provisioning.skills_cli import SkillsCli

READY_CONTENT = "v1\n"
#: Set while the previous worker still runs: the live marker is not removed, only replaced (by rename) once ready.
BEFORE_DRAIN_ENV = "FACTORY_INIT_BEFORE_DRAIN"
BEFORE_DRAIN = "before-drain"


class Need(StrEnum):
    MANDATORY = "mandatory"
    OPTIONAL = "optional"


def ready_marker() -> Path:
    return get_data_dir("skills") / "ready"


def setup_outcome() -> Path:
    return get_data_dir("skills") / "setup-outcome"


def before_drain() -> bool:
    return os.environ.get(BEFORE_DRAIN_ENV, "") == "1"


def write_atomically(path: Path, content: str) -> None:
    """Write *path* by atomic rename, so a reader never sees a half-written file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(content, encoding="utf-8")
    staged.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o600)
    staged.replace(path)


def write_ready_marker(path: Path) -> None:
    write_atomically(path, READY_CONTENT)


def open_slack_dm_channels(echo: Callable[[str], None]) -> None:
    """Open the IM channel of every Slack-bot overlay that has none cached yet (the `slack` stage runs it)."""
    provision_all_overlay_dm_channels(echo=echo)


def _pyright_registrar() -> PyrightPluginRegistrar:
    return PyrightPluginRegistrar()


@dataclass
class AgentHome:
    """What the steps share: the resolved teatree tree, one skills CLI, the declared-source outcomes."""

    echo: Callable[[str], None]
    skills_cli: SkillsCli = field(default_factory=SkillsCli)
    repo: Path = field(default_factory=Path)
    source_outcomes: list[CloneInstall] = field(default_factory=list)
    marker: Path = field(default_factory=ready_marker)
    pyright: PyrightPluginRegistrar = field(default_factory=_pyright_registrar)

    def reset_marker(self) -> None:
        if before_drain():
            raise AgentStepSkippedError(BEFORE_DRAIN)
        self.marker.unlink(missing_ok=True)

    def resolve_repo(self) -> None:
        repo = find_main_clone()
        if repo is None or not (repo / "apm.yml").is_file():
            raise AgentStepRefusedError
        self.repo = repo
        self.echo(f"Teatree repo: {repo}")

    def turn_claude_attribution_off(self) -> None:
        settings_file = Path.home() / ".claude" / "settings.json"
        settings = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.is_file() else {}
        write_atomically(settings_file, json.dumps({**settings, **attribution_settings(self.repo)}, indent=2) + "\n")

    def register_factory_hooks(self) -> None:
        _require(ready=write_factory_hooks(self.repo))

    def link_skills(self) -> None:
        for _label, skills_dir in agent_skill_dirs():
            skills_dir.mkdir(parents=True, exist_ok=True)
        _require(ready=_sync_runtime_skill_links(clone_root(), list(CORE_EXCLUDED_SKILLS), self.repo / "apm.yml"))

    def provision_mandated_skills(self) -> None:
        _require(ready=MandatedSkillProvisioner(self.repo, cli=self.skills_cli).provision(self.echo))

    def install_declared_skills(self) -> None:
        self.source_outcomes = install_declared_sources(
            cache_root=get_data_dir("skill-sources"),
            demand_names=set(demanded_skill_names()),
            manifest=self.repo / "apm.yml",
        )
        for outcome in self.source_outcomes:
            self.echo(outcome.render())
        dispatchable = _assess_dispatched_skills(demanded_skill_names(), self.source_outcomes, receipt=setup_outcome())
        _require(ready=dispatchable)

    def refresh_skill_inventory(self) -> None:
        inventory = get_data_dir("skills") / "inventory.json"
        _require(ready=_refresh_skill_inventory(inventory, cli=self.skills_cli, echo=self.echo))

    def register_t3_plugin(self) -> None:
        _require(ready=PluginRegistrar(self.repo).install())

    def audit_skill_pins(self) -> None:
        SkillPinAuditor(self.repo, default_record_path()).audit(self.echo)

    def register_pyright_plugin(self) -> None:
        _require(ready=self.pyright.install())

    def install_pyright_langserver(self) -> None:
        _require(ready=self.pyright.ensure_langserver())

    def route_notion(self) -> None:
        self.echo("Provisioning the declared Notion routes.")
        provision_declared_notion_routing()

    def write_marker(self) -> None:
        write_ready_marker(self.marker)


def _require(*, ready: bool) -> None:
    if not ready:
        raise AgentStepRefusedError


@dataclass(frozen=True, slots=True)
class AgentStep:
    name: str
    need: Need
    timeout_seconds: int
    action: Callable[[AgentHome], None]
    fix: str = ""
    network: bool = False

    @property
    def mandatory(self) -> bool:
        return self.need is Need.MANDATORY


_REDEPLOY = "redeploy once it is fixed"

#: In run order. Each limit is per attempt and generous: a tight one would be a new boot failure in both venues.
AGENT_STEPS = (
    AgentStep("ready-reset", Need.MANDATORY, 10, AgentHome.reset_marker, "make the agent home volume writable"),
    AgentStep(
        "teatree-tree",
        Need.MANDATORY,
        10,
        AgentHome.resolve_repo,
        "point FACTORY_SRC_DIR at the image's teatree tree (pyproject.toml, .git, apm.yml) and rebuild the image",
    ),
    AgentStep(
        "claude-attribution",
        Need.MANDATORY,
        10,
        AgentHome.turn_claude_attribution_off,
        f"keep {HEADLESS_SETTINGS_TEMPLATE} in the image and make ~/.claude writable",
    ),
    AgentStep(
        "factory-hooks",
        Need.MANDATORY,
        10,
        AgentHome.register_factory_hooks,
        f"keep {FACTORY_HOOKS_RELATIVE} in the image and make ~/.claude writable",
    ),
    AgentStep(
        "skill-links", Need.MANDATORY, 60, AgentHome.link_skills, f"read the skill-link error above and {_REDEPLOY}"
    ),
    AgentStep(
        "mandated-skills",
        Need.MANDATORY,
        600,
        AgentHome.provision_mandated_skills,
        f"check the network path to the pinned skill packages and the pins in apm.yml; {_REDEPLOY}",
        network=True,
    ),
    AgentStep(
        "declared-skills",
        Need.MANDATORY,
        600,
        AgentHome.install_declared_skills,
        f"install the dispatched skills named in skills/setup-outcome; {_REDEPLOY}",
        network=True,
    ),
    AgentStep(
        "skill-inventory",
        Need.MANDATORY,
        120,
        AgentHome.refresh_skill_inventory,
        f"check that the skills CLI runs in the image (see above); {_REDEPLOY}",
    ),
    AgentStep("skill-pin-audit", Need.OPTIONAL, 120, AgentHome.audit_skill_pins),
    AgentStep(
        "t3-plugin",
        Need.MANDATORY,
        120,
        AgentHome.register_t3_plugin,
        f"check that the Claude CLI and the plugin files under FACTORY_SRC_DIR are in the image; {_REDEPLOY}",
    ),
    AgentStep("pyright-plugin", Need.OPTIONAL, 300, AgentHome.register_pyright_plugin),
    AgentStep("pyright-langserver", Need.OPTIONAL, 300, AgentHome.install_pyright_langserver),
    AgentStep("notion-routing", Need.OPTIONAL, 60, AgentHome.route_notion),
    AgentStep("ready-marker", Need.MANDATORY, 10, AgentHome.write_marker, "make the agent home volume writable"),
)
