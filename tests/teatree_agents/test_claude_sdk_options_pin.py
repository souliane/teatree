"""Pin what a ``claude_sdk`` session receives: its context, its turns, its prefix.

The owner guardrail on the cheap-lane work is that none of it may change the
subscription lane. That lane is not addressed by any of it — the changes live in
the loop's review-dispatch rules and in the metered harness — so the guarantee is
cheap to give and worth nothing unspoken: a later edit to
:func:`~teatree.agents._runner_options._build_options` or to
:func:`~teatree.agents.prompt.build_system_context` would move it silently, on a
lane with no cost signal to notice.

So this pins the three axes by name.

1. **Prefix** — the ``claude_code`` preset is APPENDED to, never replaced, and its
    per-run dynamic sections stay excluded. Prompt caching here is CLI-internal and
    exposes no ``cache_control`` surface, so prefix STABILITY is the only lever
    teatree has over the hit rate.
2. **Context** — the system context reaches the SDK verbatim, and
    ``build_system_context`` still leads with the stable framing rather than the
    per-task identity.
3. **Turns** — ``max_turns`` comes from ``agent_max_turns(phase)`` and nothing
    else, so the per-run ceiling stays the fixed value.

Beside the named axes, the whole options object (minus the ambient ``env`` and
``debug_stderr``, and with the session issued for the dispatch left unnamed) and the
rendered system context are hashed over a fixed task and fixture skills, so a field no
axis names cannot move either. A deliberate change updates the matching constant in the
same commit.
"""

import contextlib
import dataclasses
import hashlib
import inspect
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Generator, Mapping
from pathlib import Path
from unittest.mock import patch

from claude_agent_sdk.types import SystemPromptPreset
from django.test import TestCase

from teatree.agents import permission_modes
from teatree.agents._runner_options import _EXTERNAL_CONTACT_BUILTINS, SpawnOverrides, _build_options, agent_max_turns
from teatree.agents.coding_prompt import coding_opening
from teatree.agents.compaction_guard import CompactionGuard
from teatree.agents.model_tiering import tier_models
from teatree.agents.prompt import build_system_context
from teatree.agents.sdk_tool_map import sdk_disallowed_tools_for_phase
from teatree.cli.agent import _launch_claude, agent
from teatree.cli.doctor import IntrospectionHelpers
from teatree.config.control_database import URL_SETTING
from teatree.config.settings import OverlayEntry
from teatree.core.modelkit.phase_tools import disallowed_tools_for_phase, mcp_write_tools_for_phase, tools_for_phase
from teatree.core.models import ConfigSetting, IssuedSession, Session, Task, Ticket
from teatree.core.overlay import OverlayBase, OverlayConfig, ProvisionStep
from teatree.core.overlays.metadata import MetadataHooks
from tests._control_store import bound_control_store
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import bind_hooks

_SYSTEM_CONTEXT = "You are a TeaTree headless agent executing a task.\n\n[pinned marker]"

# Every headless spawn loads only the injected teatree MCP server (strict_mcp_config).
_PREVIOUS_OPTIONS_SHA256 = "e206289ef62fd95b840e862fc78bf812be16345e3a36620ecb7af36fa06263d6"
_OPTIONS_SHA256 = "30dea5aaba9f538d227a1b8b30ec2a20f7828118cbee3aa0eb8fd7450cb1b316"
_SYSTEM_CONTEXT_SHA256 = "0fdf9961f4fe1302b1849864bb84e7893cfcf18a77ad9453653bf63f587d1760"

_SKILLS = ["pin-lifecycle", "pin-companion"]


class TestClaudeSdkOptionsPin(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = Ticket.objects.create()

    def _options(self, *, phase: str = "coding"):
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session, phase=phase)
        return _build_options(task, _SYSTEM_CONTEXT, phase=phase, skills=[])

    def test_prefix_appends_to_the_claude_code_preset_with_dynamic_sections_excluded(self) -> None:
        prompt = self._options().system_prompt

        assert isinstance(prompt, dict | SystemPromptPreset)
        assert prompt["type"] == "preset"
        assert prompt["preset"] == "claude_code"
        assert prompt["exclude_dynamic_sections"] is True

    def test_context_reaches_the_sdk_verbatim(self) -> None:
        assert self._options().system_prompt["append"] == _SYSTEM_CONTEXT

    def test_system_context_still_leads_with_the_stable_framing(self) -> None:
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")

        context = build_system_context(task, skills=[])

        assert context.startswith(
            "\n".join((*coding_opening(task.phase), "You are a TeaTree headless agent executing a task."))
        )

    def test_turn_ceiling_is_the_phase_ceiling_and_nothing_else(self) -> None:
        assert self._options().max_turns == agent_max_turns("coding")

    def test_headless_permission_mode_and_external_contact_denials_are_unchanged(self) -> None:
        options = self._options()

        assert options.permission_mode == permission_modes.UNATTENDED
        assert set(_EXTERNAL_CONTACT_BUILTINS) <= set(options.disallowed_tools)


def _canonical(value: object) -> object:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(json.dumps(_canonical(item), sort_keys=True) for item in value)
    if inspect.ismethod(value):
        return {"method": value.__func__.__qualname__, "bound_to": _canonical(value.__self__)}
    return _canonical_leaf(value)


def _canonical_leaf(value: object) -> object:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Path):
        return str(value)
    if inspect.isfunction(value):
        return f"{value.__module__}.{value.__qualname__}"
    return type(value).__qualname__


def _sha256(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class TestClaudeSdkDispatchIsPinned(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "claude_sdk")
        ticket = Ticket.objects.create(pk=424_242, issue_url="https://example.com/org/repo/-/issues/7")
        session = Session.objects.create(ticket=ticket)
        self.task = Task.objects.create(pk=424_242, ticket=ticket, session=session, phase="coding")
        skills_dir = Path(tempfile.mkdtemp())
        for name in _SKILLS:
            (skills_dir / name).mkdir()
            (skills_dir / name / "SKILL.md").write_text(f"# {name}\n\nFixture body for {name}.\n", encoding="utf-8")
        self._skills_dir = skills_dir

    def _dispatch(self) -> tuple[str, dict[str, object]]:
        with (
            patch("teatree.skill_support.index.DEFAULT_SKILLS_DIR", self._skills_dir),
            patch("teatree.agents.skill_injection.harness_skills_dirs", return_value=[self._skills_dir]),
        ):
            system_context = build_system_context(
                self.task, skills=_SKILLS, lifecycle_skill="pin-lifecycle", stage_skills=[]
            ).replace(str(self._skills_dir), "<skills-dir>")
            options = _build_options(self.task, system_context, phase="coding", skills=_SKILLS)
        serialised = _canonical(options)
        assert isinstance(serialised, dict)
        for ambient in ("env", "debug_stderr"):
            serialised.pop(ambient)
        # Issued afresh on every dispatch, so it is checked to be this task's and hashed unnamed, as before issuing.
        assert IssuedSession.objects.filter(session_id=serialised["session_id"], task=self.task).exists()
        serialised["session_id"] = None
        return system_context, serialised

    def test_the_system_context_is_unchanged(self) -> None:
        system_context, _ = self._dispatch()
        assert hashlib.sha256(system_context.encode()).hexdigest() == _SYSTEM_CONTEXT_SHA256

    def test_the_options_are_unchanged(self) -> None:
        _, options = self._dispatch()
        assert _sha256(options) == _OPTIONS_SHA256

    def test_the_coding_surface_change_only_withholds_the_coordinators_message_writes(self) -> None:
        _, options = self._dispatch()
        servers = options["mcp_servers"]
        assert isinstance(servers, dict)
        server = servers["teatree"]
        assert isinstance(server, dict)
        assert server["args"] == [
            "mcp",
            "serve",
            "--withhold-write",
            "slack_delete",
            "--withhold-write",
            "slack_edit",
            "--withhold-write",
            "slack_unreact",
        ]
        server["args"] = ["mcp", "serve"]
        assert _sha256(options) == "97ee7b73b5b252da39ee5b843d1f54ae53dba1d702b07918bc4f4a42ef28d796"

    def test_the_model_tiers_change_only_the_advisor_model_of_a_coding_run(self) -> None:
        _, options = self._dispatch()
        assert json.loads(str(options["settings"])) == {"advisorModel": tier_models()["frontier"]}
        previous = {**options, "settings": json.dumps({"advisorModel": "claude-sonnet-5-5"})}
        assert _sha256(previous) == _PREVIOUS_OPTIONS_SHA256


# The answering phase's allowance on main, written out rather than computed: read, search, recall and web,
# and no shell, no write, no dispatch and no mcp_write. Widening what the coordinator may propose never widens this.
_MAINS_ANSWERING_ALLOWED = frozenset({"read_file", "search_files", "recall_memory", "web_fetch", "web_search"})
_MAINS_ANSWERING_DENIED = frozenset(
    {"dispatch_subtask", "edit_file", "mcp_write", "record_attempt", "shell", "write_file"}
)
_MAINS_ANSWERING_SDK_DENIALS = frozenset(
    {"Agent", "Bash", "BashOutput", "Edit", "KillBash", "KillShell", "NotebookEdit", "Task", "Write"}
)
_ANSWERING_SDK_ALLOWED = frozenset({"Read", "Grep", "Glob", "WebFetch", "WebSearch"})


class TestTheAnsweringPhaseKeepsMainsToolTable(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.ticket = Ticket.objects.create()

    def _sdk_options(self):
        session = Session.objects.create(ticket=self.ticket)
        task = Task.objects.create(ticket=self.ticket, session=session, phase="answering")
        return _build_options(task, _SYSTEM_CONTEXT, phase="answering", skills=[])

    def test_the_phase_table_is_mains(self) -> None:
        assert tools_for_phase("answering") == _MAINS_ANSWERING_ALLOWED
        assert disallowed_tools_for_phase("answering") == _MAINS_ANSWERING_DENIED
        assert mcp_write_tools_for_phase("answering") == frozenset()

    def test_the_sdk_names_denied_are_mains(self) -> None:
        assert frozenset(sdk_disallowed_tools_for_phase("answering")) == _MAINS_ANSWERING_SDK_DENIALS

    def test_the_claude_builder_denies_mains_tools_and_every_contact_builtin_and_allows_the_rest(self) -> None:
        denied = set(self._sdk_options().disallowed_tools)

        assert denied == _MAINS_ANSWERING_SDK_DENIALS | set(_EXTERNAL_CONTACT_BUILTINS)
        assert denied.isdisjoint(_ANSWERING_SDK_ALLOWED)

    def test_the_claude_builder_launches_the_teatree_server_read_only(self) -> None:
        server = self._sdk_options().mcp_servers["teatree"]

        assert server["args"][-1] == "--read-only"
        assert "--allow-write" not in server["args"]


_COMPACTION_SWITCHES = ("DISABLE_COMPACT", "DISABLE_AUTO_COMPACT", "autoCompactEnabled")

type _Launch = tuple[list[str], dict[str, str]]


def _carries_a_compaction_switch(launch: _Launch) -> bool:
    argv, env = launch
    return any(switch in env or any(switch in arg for arg in argv) for switch in _COMPACTION_SWITCHES)


class TestOnlyABoundedFactoryChildRunsUncompacted(TestCase):
    """The compaction switch reaches only a bounded factory child that asks for it, never an attended session."""

    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp())
        self._env = {"DJANGO_SETTINGS_MODULE": "teatree.settings", "HOME": str(root / "home"), "PATH": "/pin/bin"}

    def _launch(self, exec_target: str, launch: Callable[[], None], extra_env: dict[str, str]) -> _Launch:
        calls: list[_Launch] = []

        def record(_file: str, argv: list[str]) -> None:
            calls.append((list(argv), dict(os.environ)))

        with (
            patch.dict(os.environ, {**self._env, **extra_env}, clear=True),
            patch("shutil.which", return_value="/pin/bin/claude"),
            patch(exec_target, side_effect=record),
        ):
            launch()
        [call] = calls
        return call

    def _agent_session(self, extra_env: dict[str, str] | None = None) -> _Launch:
        def launch() -> None:
            _launch_claude(
                task="",
                project_root=Path("/pin/project"),
                context_lines=["You are working on a TeaTree project."],
                skills=["t3:code"],
                ask_user_which_skill=False,
            )

        with patch.object(IntrospectionHelpers, "editable_info", return_value=(True, "file:///pin/teatree")):
            return self._launch("teatree.cli.agent.os.execvp", launch, extra_env or {})

    def _factory_task(self) -> Task:
        ticket = Ticket.objects.create()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def test_a_claude_child_dispatch_runs_with_compaction_off_on_top_of_its_credential(self) -> None:
        overrides = SpawnOverrides(env={"ANTHROPIC_API_KEY": "key-x"}, compaction_guard=CompactionGuard())

        options = _build_options(self._factory_task(), _SYSTEM_CONTEXT, phase="coding", skills=[], overrides=overrides)

        assert options.env == {"ANTHROPIC_API_KEY": "key-x", "DISABLE_COMPACT": "1"}
        assert "PreCompact" in (options.hooks or {})

    def test_a_dispatch_without_a_claude_child_gets_no_switch(self) -> None:
        options = _build_options(self._factory_task(), _SYSTEM_CONTEXT, phase="coding", skills=[])

        assert "DISABLE_COMPACT" not in options.env
        assert "PreCompact" not in (options.hooks or {})

    def test_the_attended_agent_session_carries_no_compaction_switch(self) -> None:
        assert not _carries_a_compaction_switch(self._agent_session())

    def test_a_switch_leaked_into_the_agent_session_env_fails_the_pin(self) -> None:
        leaked = self._agent_session({"DISABLE_COMPACT": "1"})

        assert not _carries_a_compaction_switch(self._agent_session())
        assert _carries_a_compaction_switch(leaked)


_INTERACTIVE_AGENT_PIN = "2d82d45f5ce655a0f852021ae2c20a0b25d3a6a8d03460eb0fe8d1dd4a003b3b"

_FACTORY_ONLY_MARKER = "factory-only-pin-marker"
_PIN_ROOT = "<pin-root>"
_PIN_PATH = "<pin-path>"
_PIN_CONTROL_DB = "<pin-control-db>"
_PIN_OVERLAY = "t3-pin"
_PIN_REMOTE_PATTERN = "*example.com:pin/*"
_REAL_WHICH = shutil.which

type _Exec = tuple[list[str], dict[str, str]]


class _PinMetadata(MetadataHooks):
    skill_path = "skills/t3-pin/SKILL.md"

    def get_skill_metadata(self):
        return {"skill_path": self.skill_path, "remote_patterns": [_PIN_REMOTE_PATTERN]}


class _PinOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return ["pin/project"]

    def get_provision_steps(self, worktree) -> list[ProvisionStep]:
        return []


def _which_claude(name: str, *args, **kwargs) -> str | None:
    return "/pin/bin/claude" if name == "claude" else _REAL_WHICH(name, *args, **kwargs)


class TestInteractiveSessionsArePinned(TestCase):
    """The owner's attended sessions receive exactly this command and the environment they were launched from.

    The command is composed by the public entry point from a fixture world: a git checkout, an empty config
    store, a skill-metadata cache and one installed overlay. Only the entry-point registry, the install-mode
    introspection and the ``claude`` binary lookup are fixtures; discovery, selection and composition run.
    The environment keeps the control database address, which the session's ``t3`` commands read.
    """

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp())
        self._project = make_git_repo(self._root / "project")
        run_git(self._project, "remote", "add", "origin", "git@example.com:pin/project.git")
        (self._project / "pyproject.toml").write_text('[project]\nname = "pin-project"\n', encoding="utf-8")
        self._store = bound_control_store(self)
        cache = self._root / "data" / "teatree" / "skill-metadata.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(
            json.dumps(
                {"skill_path": _PinMetadata.skill_path, "remote_patterns": [_PIN_REMOTE_PATTERN], "skill_index": []}
            ),
            encoding="utf-8",
        )
        self._overlay = _PinOverlay()
        self._metadata = _PinMetadata()
        bind_hooks(self._overlay, self._metadata)
        self._overlay.config = OverlayConfig(companion_skills=["t3:review"])
        self._git_path = str(Path(_REAL_WHICH("git") or "/usr/bin/git").parent)
        self._env = {
            "DJANGO_SETTINGS_MODULE": "teatree.settings",
            "HOME": str(self._root / "home"),
            "PATH": self._git_path,
            URL_SETTING: self._store.url,
            "XDG_DATA_HOME": str(self._root / "data"),
        }

    def _scrub(self, value: str) -> str:
        replacements = (
            (str(self._root.resolve()), _PIN_ROOT),
            (str(self._root), _PIN_ROOT),
            (self._git_path, _PIN_PATH),
            (self._store.url, _PIN_CONTROL_DB),
        )
        for real, placeholder in replacements:
            value = value.replace(real, placeholder)
        return value

    @contextlib.contextmanager
    def _world(self, extra_env: Mapping[str, str] | None = None) -> Generator[None]:
        installed = [OverlayEntry(name=_PIN_OVERLAY, overlay_class=f"{__name__}:_PinOverlay")]
        with (
            patch.dict(os.environ, {**self._env, **(extra_env or {})}, clear=True),
            contextlib.chdir(self._project),
            patch("teatree.config.discover_overlays", return_value=installed),
            patch("teatree.core.overlay_loader._discover_overlays", return_value={_PIN_OVERLAY: self._overlay}),
        ):
            yield

    def _exec(
        self, exec_target: str, compose: Callable[[], object], extra_env: Mapping[str, str] | None = None
    ) -> _Exec:
        calls: list[_Exec] = []

        def record(_file: str, argv: list[str]) -> None:
            calls.append(
                ([self._scrub(arg) for arg in argv], {key: self._scrub(value) for key, value in os.environ.items()})
            )

        with (
            self._world(extra_env),
            patch("shutil.which", side_effect=_which_claude),
            patch(exec_target, side_effect=record),
        ):
            compose()
        [session] = calls
        return session

    def _agent_session(self, extra_env: Mapping[str, str] | None = None) -> _Exec:
        with patch.object(IntrospectionHelpers, "editable_info", return_value=(True, "file:///pin/teatree")):
            return self._exec("teatree.cli.agent.os.execvp", lambda: agent(task="", phase="", skill=[]), extra_env)

    def _launching_env(self) -> dict[str, str]:
        return {key: self._scrub(value) for key, value in self._env.items()}

    def _assert_pinned(self) -> None:
        argv, env = self._agent_session()
        assert _sha256(argv) == _INTERACTIVE_AGENT_PIN
        assert env == self._launching_env()

    def test_the_attended_sessions_match_their_pins(self) -> None:
        self._assert_pinned()
        assert self._launching_env()[URL_SETTING] == _PIN_CONTROL_DB

    def test_factory_only_settings_reach_no_attended_session(self) -> None:
        factory_only = {
            "agent_stage_models": {"coding": {"model": "cheap"}, "reviewing": {"model": "balanced"}},
            "agent_skill_models": {"t3:code": [{"floor": "frontier"}]},
            "agent_honesty_model": "balanced",
            "openai_compatible_lane": "bulk",
        }
        self._store.set_settings(factory_only)
        for key, value in factory_only.items():
            ConfigSetting.objects.set_value(key, value)

        self._assert_pinned()

    def test_a_factory_skill_planted_in_the_overlay_skill_metadata_fails_the_agent_pin(self) -> None:
        assert _sha256(self._agent_session()[0]) == _INTERACTIVE_AGENT_PIN

        self._metadata.skill_path = f"skills/{_FACTORY_ONLY_MARKER}/SKILL.md"

        assert _sha256(self._agent_session()[0]) != _INTERACTIVE_AGENT_PIN

    def test_the_factory_lane_planted_in_the_launching_env_fails_the_env_pin(self) -> None:
        self._assert_pinned()

        assert self._agent_session({"T3_OPENAI_COMPATIBLE_LANE": "factory"})[1] != self._launching_env()
