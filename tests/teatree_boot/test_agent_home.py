"""The init role's `agent-home` stage: the instance steps the old strict setup ran, in its order, mandatory or not."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command

from teatree.boot import agent_home, boot_converge, init_step_limits
from teatree.boot.agent_home import AGENT_STEPS, AgentStep
from teatree.boot.boot_converge import (
    EXIT_CODE_BY_BOOT_STAGE,
    BootConverge,
    BootStage,
    ConvergeError,
    ConvergeSettings,
    Stage,
)
from teatree.deploy_layout import HEADLESS_SETTINGS_TEMPLATE
from teatree.llm.claude_settings_template import FACTORY_HOOKS_RELATIVE, TEMPLATE_RELATIVE, factory_hook_settings

#: The instance steps of `t3 setup --strict-agent-skills` (src/teatree/cli/setup/command.py `run`), in that order,
#: without the ones the stage drops (git hooks, MCP check, Notion report) and the DM channels the `slack` stage opens.
OLD_SETUP_ORDER = [
    "find_main_clone",
    "_sync_runtime_skill_links",
    "MandatedSkillProvisioner",
    "install_declared_sources",
    "_assess_dispatched_skills",
    "_refresh_skill_inventory",
    "SkillPinAuditor",
    "PluginRegistrar",
    "PyrightPluginRegistrar.install",
    "PyrightPluginRegistrar.ensure_langserver",
    "provision_declared_notion_routing",
]
MANDATORY = [
    "ready-reset",
    "teatree-tree",
    "claude-attribution",
    "factory-hooks",
    "skill-links",
    "mandated-skills",
    "declared-skills",
    "skill-inventory",
    "t3-plugin",
    "ready-marker",
]
OPTIONAL = ["skill-pin-audit", "pyright-plugin", "pyright-langserver", "notion-routing"]
STEP_LINE = re.compile(
    r"^factory-init: step=(?P<name>[a-z0-9-]+) seconds=\d+\.\d status=(?P<status>ok|warn|fail|skip) reason=(?P<reason>\S+)$",
    re.MULTILINE,
)
TOKEN_REF = "factory/slack"
SHIPPED_TREE = Path(__file__).resolve().parents[2]
SHIPPED_SETTINGS_TEMPLATE = SHIPPED_TREE / HEADLESS_SETTINGS_TEMPLATE

pytestmark = pytest.mark.django_db


class Collaborators:
    """Every collaborator the steps call, faked: each call is recorded; a named one fails, crashes or hangs."""

    def __init__(self, repo: Path, *, fail: str = "", crash: str = "", hang: str = "", fail_times: int = 99) -> None:
        self.repo = repo
        self.fail = fail
        self.crash = crash
        self.hang = hang
        self.fail_times = fail_times
        self.calls: list[str] = []

    def answer(self, name: str) -> bool:
        self.calls.append(name)
        if name == self.hang:
            time.sleep(5)
        if name == self.crash:
            raise RuntimeError(name)
        return not (name == self.fail and self.calls.count(name) <= self.fail_times)

    def stand_in(self, name: str) -> Callable[..., object]:
        fake = self

        class Instance:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                pass

            @staticmethod
            def install(*_args: object, **_kwargs: object) -> bool:
                return fake.answer(f"{name}.install" if name == "PyrightPluginRegistrar" else name)

            @staticmethod
            def ensure_langserver() -> bool:
                return fake.answer(f"{name}.ensure_langserver")

            @staticmethod
            def provision(_echo: object) -> bool:
                return fake.answer(name)

            @staticmethod
            def audit(_echo: object) -> None:
                fake.answer(name)

        return Instance

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def find_main_clone() -> Path | None:
            return self.repo if self.answer("find_main_clone") else None

        def declared(**_options: object) -> list[object]:
            self.answer("install_declared_sources")
            return []

        def routing() -> None:
            if not self.answer("provision_declared_notion_routing"):
                raise RuntimeError

        monkeypatch.setattr(agent_home, "find_main_clone", find_main_clone)
        for name in ("MandatedSkillProvisioner", "SkillPinAuditor", "PluginRegistrar", "PyrightPluginRegistrar"):
            monkeypatch.setattr(agent_home, name, self.stand_in(name))
        monkeypatch.setattr(agent_home, "SkillsCli", object)
        monkeypatch.setattr(
            agent_home, "_sync_runtime_skill_links", lambda *_a: self.answer("_sync_runtime_skill_links")
        )
        monkeypatch.setattr(agent_home, "install_declared_sources", declared)
        monkeypatch.setattr(
            agent_home, "_assess_dispatched_skills", lambda *_a, **_k: self.answer("_assess_dispatched_skills")
        )
        monkeypatch.setattr(
            agent_home, "_refresh_skill_inventory", lambda *_a, **_k: self.answer("_refresh_skill_inventory")
        )
        monkeypatch.setattr(agent_home, "provision_declared_notion_routing", routing)
        monkeypatch.setattr(init_step_limits, "pause_before_retry", lambda _seconds: None)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(agent_home.BEFORE_DRAIN_ENV, raising=False)
    monkeypatch.setattr(agent_home, "get_data_dir", lambda sub: tmp_path / "data" / sub)
    tree = tmp_path / "src"
    tree.mkdir()
    (tree / "apm.yml").write_text("dependencies: {}\n", encoding="utf-8")
    (tree / TEMPLATE_RELATIVE).parent.mkdir()
    shutil.copy(SHIPPED_SETTINGS_TEMPLATE, tree / TEMPLATE_RELATIVE)
    (tree / FACTORY_HOOKS_RELATIVE).parent.mkdir()
    shutil.copy(SHIPPED_TREE / FACTORY_HOOKS_RELATIVE, tree / FACTORY_HOOKS_RELATIVE)
    return tree


def fakes_for(fakes: Collaborators, monkeypatch: pytest.MonkeyPatch) -> Collaborators:
    fakes.install(monkeypatch)
    return fakes


def converge() -> tuple[BootConverge, StringIO, StringIO]:
    out, err = StringIO(), StringIO()
    settings = ConvergeSettings(
        overlay_name="t3-teatree", slack_token_ref=TOKEN_REF, preset_loops_off="", disabled_loops=""
    )
    return BootConverge(settings, out=out, err=err), out, err


def marker(repo: Path) -> Path:
    return repo.parent / "data" / "skills" / "ready"


def statuses(out: StringIO) -> dict[str, str]:
    return {match["name"]: match["status"] for match in STEP_LINE.finditer(out.getvalue())}


class TestAgentHomeParity:
    def test_it_calls_what_setup_called_in_the_same_order_and_writes_the_marker_last(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes = fakes_for(Collaborators(repo), monkeypatch)
        stage, out, _err = converge()

        stage.run([Stage.AGENT_HOME])

        assert fakes.calls == OLD_SETUP_ORDER
        assert marker(repo).read_text(encoding="utf-8") == "v1\n"
        names = [match["name"] for match in STEP_LINE.finditer(out.getvalue())]
        assert names == [step.name for step in AGENT_STEPS] + ["converge-agent-home"]
        assert names[0] == "ready-reset"
        assert names[-2] == "ready-marker"
        assert "factory-init: step=agent-home status=ready failed=- warnings=0 seconds=" in out.getvalue()

    def test_the_mandatory_and_optional_split_is_the_declared_one(self) -> None:
        assert [step.name for step in AGENT_STEPS if step.mandatory] == MANDATORY
        assert [step.name for step in AGENT_STEPS if not step.mandatory] == OPTIONAL
        assert all(step.fix for step in AGENT_STEPS if step.mandatory)
        assert all(0 < step.timeout_seconds <= 600 for step in AGENT_STEPS)
        assert [step.name for step in AGENT_STEPS if step.network] == ["mandated-skills", "declared-skills"]

    def test_the_home_settings_turn_the_commit_and_pr_attribution_off_and_keep_every_other_key(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo), monkeypatch)
        settings_file = repo.parent / ".claude" / "settings.json"
        settings_file.parent.mkdir()
        before = {
            "statusLine": {"type": "command", "command": "t3 statusline"},
            "enabledPlugins": {"t3@souliane": True},
        }
        settings_file.write_text(json.dumps(before), encoding="utf-8")
        stage, _out, _err = converge()

        stage.run([Stage.AGENT_HOME])

        settings = json.loads(settings_file.read_text(encoding="utf-8"))
        assert settings["attribution"] == {"commit": "", "pr": ""}
        assert {key: value for key, value in settings.items() if key not in {"attribution", "hooks"}} == before

    def test_a_home_with_no_settings_file_gets_one_carrying_the_attribution_and_the_hook_set(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo), monkeypatch)
        stage, _out, _err = converge()

        stage.run([Stage.AGENT_HOME])

        written = json.loads((repo.parent / ".claude" / "settings.json").read_text(encoding="utf-8"))
        assert written == {"attribution": {"commit": "", "pr": ""}, **factory_hook_settings(repo.resolve())}

    def test_a_missing_template_fails_the_mandatory_step_and_leaves_no_ready_marker(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo), monkeypatch)
        (repo / TEMPLATE_RELATIVE).unlink()
        stage, out, _err = converge()

        with pytest.raises(ConvergeError):
            stage.run([Stage.AGENT_HOME])

        assert statuses(out)["claude-attribution"] == "fail"
        assert not marker(repo).exists()

    def test_the_marker_is_written_by_atomic_rename_with_the_content_the_worker_compares(self, tmp_path: Path) -> None:
        target = tmp_path / "skills" / "ready"

        agent_home.write_ready_marker(target)

        assert target.read_text(encoding="utf-8") == "v1\n"
        assert target.stat().st_mode & 0o777 == 0o600
        assert sorted(path.name for path in target.parent.iterdir()) == ["ready"]


def hook_registrations(*sources: dict[str, object]) -> Counter[tuple[str, str, str]]:
    """Every hook a session gets from these settings sources, keyed by event, matcher and script."""
    counted: Counter[tuple[str, str, str]] = Counter()
    for source in sources:
        for event, entries in dict(source.get("hooks") or {}).items():
            for entry in entries:
                for hook in entry["hooks"]:
                    script = hook["command"].split()[-3:]
                    counted[event, entry.get("matcher", ""), " ".join(script)] += 1
    return counted


class TestHooksReachAFactorySessionOnce:
    def test_the_agent_home_writes_the_hook_set_once_and_the_plugin_it_enables_carries_none(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo), monkeypatch)
        stage, _out, _err = converge()

        stage.run([Stage.AGENT_HOME])

        settings = json.loads((repo.parent / ".claude" / "settings.json").read_text(encoding="utf-8"))
        template = json.loads(SHIPPED_SETTINGS_TEMPLATE.read_text(encoding="utf-8"))
        assert "hooks" not in template
        assert template["enabledPlugins"]["t3@souliane"] is True
        assert not (SHIPPED_TREE / "hooks" / "hooks.json").exists()
        assert settings["hooks"] == factory_hook_settings(repo.resolve())["hooks"]
        counted = hook_registrations({**template, **settings})
        assert counted
        assert {key: count for key, count in counted.items() if count != 1} == {}

    def test_a_guard_already_in_the_home_survives_and_the_hook_set_is_added_beside_it(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo), monkeypatch)
        guards = [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/guards/refuse-raw-merge.sh"}]},
            {"hooks": [{"type": "command", "command": "/elsewhere/hooks/scripts/run-hook.sh /elsewhere/guard.py"}]},
        ]
        settings_file = repo.parent / ".claude" / "settings.json"
        settings_file.parent.mkdir()
        settings_file.write_text(json.dumps({"hooks": {"PreToolUse": guards}}), encoding="utf-8")
        stage, _out, _err = converge()

        stage.run([Stage.AGENT_HOME])

        written = json.loads(settings_file.read_text(encoding="utf-8"))["hooks"]
        ours = factory_hook_settings(repo.resolve())["hooks"]
        assert written == {**ours, "PreToolUse": [*guards, *ours["PreToolUse"]]}

    def test_a_hook_set_registered_twice_is_counted_twice(self) -> None:
        hooks = factory_hook_settings(SHIPPED_TREE)

        counted = hook_registrations(hooks, hooks)

        assert counted
        assert set(counted.values()) == {2}

    def test_a_missing_hook_set_fails_the_mandatory_step_and_leaves_no_ready_marker(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo), monkeypatch)
        (repo / FACTORY_HOOKS_RELATIVE).unlink()
        stage, out, _err = converge()

        with pytest.raises(ConvergeError):
            stage.run([Stage.AGENT_HOME])

        assert statuses(out)["factory-hooks"] == "fail"
        assert not marker(repo).exists()


class TestAMandatoryStepThatFails:
    @pytest.mark.parametrize(
        ("collaborator", "step"),
        [
            ("find_main_clone", "teatree-tree"),
            ("_sync_runtime_skill_links", "skill-links"),
            ("MandatedSkillProvisioner", "mandated-skills"),
            ("_assess_dispatched_skills", "declared-skills"),
            ("_refresh_skill_inventory", "skill-inventory"),
            ("PluginRegistrar", "t3-plugin"),
        ],
    )
    def test_it_stops_the_stage_names_the_step_and_its_fix_and_leaves_no_marker(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, collaborator: str, step: str
    ) -> None:
        marker(repo).parent.mkdir(parents=True)
        marker(repo).write_text("v1\n", encoding="utf-8")
        fakes_for(Collaborators(repo, fail=collaborator), monkeypatch)
        stage, out, err = converge()

        with pytest.raises(ConvergeError) as refusal:
            stage.run([Stage.AGENT_HOME])

        assert refusal.value.stage is BootStage.SETUP
        assert not marker(repo).exists(), "a stale marker from the last boot must not let the worker start"
        fatal = [line for line in err.getvalue().splitlines() if "FATAL" in line]
        assert len(fatal) == 1
        assert fatal[0].startswith(f"factory-init: FATAL step={step} refused. Fix: ")
        assert statuses(out)[step] == "fail"
        assert f"factory-init: step=agent-home status=failed failed={step} warnings=0" in out.getvalue()

    def test_the_management_command_exits_with_the_setup_stage_code(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo, fail="PluginRegistrar"), monkeypatch)

        with pytest.raises(SystemExit) as exited:
            call_command(
                "boot_converge",
                "agent-home",
                "--overlay-name",
                "t3-teatree",
                "--slack-token-ref",
                TOKEN_REF,
                stdout=StringIO(),
                stderr=StringIO(),
            )

        assert exited.value.code == EXIT_CODE_BY_BOOT_STAGE[BootStage.SETUP] == 75
        assert not marker(repo).exists()

    def test_a_network_step_whose_result_is_missing_is_tried_again_before_it_fails(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes = fakes_for(Collaborators(repo, fail="MandatedSkillProvisioner", fail_times=2), monkeypatch)
        stage, out, err = converge()

        stage.run([Stage.AGENT_HOME])

        assert fakes.calls.count("MandatedSkillProvisioner") == 3
        assert err.getvalue().count("factory-init: step=mandated-skills attempt failed") == 2
        assert statuses(out)["mandated-skills"] == "ok"
        assert marker(repo).exists()

    def test_a_local_step_is_not_tried_again(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fakes = fakes_for(Collaborators(repo, fail="PluginRegistrar", fail_times=1), monkeypatch)
        stage, _out, _err = converge()

        with pytest.raises(ConvergeError):
            stage.run([Stage.AGENT_HOME])

        assert fakes.calls.count("PluginRegistrar") == 1

    def test_a_step_that_runs_past_its_limit_fails_instead_of_hanging_the_boot(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fakes_for(Collaborators(repo, hang="PluginRegistrar"), monkeypatch)
        quick = tuple(
            AgentStep(step.name, step.need, 1, step.action, step.fix, network=step.network)
            if step.name == "t3-plugin"
            else step
            for step in AGENT_STEPS
        )
        monkeypatch.setattr(agent_home, "AGENT_STEPS", quick)
        stage, out, err = converge()
        started = time.monotonic()

        with pytest.raises(ConvergeError):
            stage.run([Stage.AGENT_HOME])

        assert time.monotonic() - started < 4
        assert "factory-init: FATAL step=t3-plugin timeout. Fix: " in err.getvalue()
        assert "step=t3-plugin seconds=1.0 status=fail reason=timeout" in out.getvalue()


class TestAnOptionalStepThatFails:
    @pytest.mark.parametrize(
        ("collaborator", "step", "crashes"),
        [
            ("PyrightPluginRegistrar.install", "pyright-plugin", False),
            ("PyrightPluginRegistrar.ensure_langserver", "pyright-langserver", False),
            ("provision_declared_notion_routing", "notion-routing", True),
            ("SkillPinAuditor", "skill-pin-audit", True),
        ],
    )
    def test_it_warns_once_and_the_marker_is_still_written(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, collaborator: str, step: str, *, crashes: bool
    ) -> None:
        fakes = (
            fakes_for(Collaborators(repo, crash=collaborator), monkeypatch)
            if crashes
            else fakes_for(Collaborators(repo, fail=collaborator), monkeypatch)
        )
        stage, out, err = converge()

        stage.run([Stage.AGENT_HOME])

        assert fakes.calls == OLD_SETUP_ORDER
        assert statuses(out)[step] == "warn"
        warnings = [line for line in err.getvalue().splitlines() if line.startswith(f"factory-init: WARN step={step} ")]
        assert len(warnings) == 1
        assert "FATAL" not in err.getvalue()
        assert "factory-init: step=agent-home status=ready failed=- warnings=1" in out.getvalue()
        assert marker(repo).read_text(encoding="utf-8") == "v1\n"


class TestBeforeTheDrain:
    def test_the_live_marker_is_never_removed_while_the_previous_worker_runs(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        marker(repo).parent.mkdir(parents=True)
        marker(repo).write_text("v1\n", encoding="utf-8")
        monkeypatch.setenv(agent_home.BEFORE_DRAIN_ENV, "1")
        fakes_for(Collaborators(repo, fail="PluginRegistrar"), monkeypatch)
        stage, out, _err = converge()

        with pytest.raises(ConvergeError):
            stage.run([Stage.AGENT_HOME])

        assert marker(repo).read_text(encoding="utf-8") == "v1\n"
        assert re.search(r"step=ready-reset seconds=\d+\.\d status=skip reason=before-drain", out.getvalue())

    def test_a_passing_early_init_still_leaves_a_marker_for_the_worker_after_the_drain(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(agent_home.BEFORE_DRAIN_ENV, "1")
        fakes_for(Collaborators(repo), monkeypatch)
        stage, _out, _err = converge()

        stage.run([Stage.AGENT_HOME])

        assert marker(repo).read_text(encoding="utf-8") == "v1\n"


class TestTheSlackStageOpensTheDmChannels:
    def test_once_per_boot_after_the_wiring(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []

        def refused(*_arguments: object, **_options: object) -> None:
            raise SystemExit(1)

        monkeypatch.setattr(agent_home, "open_slack_dm_channels", lambda _echo: opened.append("dm"))
        monkeypatch.setattr(boot_converge, "call_command", refused)
        stage, out, _err = converge()

        stage.run([Stage.SLACK])

        assert opened == ["dm"]
        names = [match["name"] for match in STEP_LINE.finditer(out.getvalue())]
        assert names == ["slack-wiring", "slack-dm-channels", "converge-slack"]


class TestAgentHome:
    def test_the_converge_process_loads_no_cli_code_until_the_agent_home_stage_runs(self) -> None:
        probe = (
            "import sys, django; django.setup(); import teatree.boot.boot_converge; "
            "loaded = sorted(name for name in sys.modules if name.startswith('teatree.cli')); "
            "print(loaded); sys.exit(1 if loaded else 0)"
        )
        run = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"},
            timeout=120,
        )

        assert run.returncode == 0, run.stdout + run.stderr
