"""SDK option-building for the agent runner — the real-environment options.

Split out of :mod:`teatree.agents.runner` for the module-health LOC cap: the
``ClaudeAgentOptions`` builder plus its model-tiering glue (:func:`_build_options`),
the worktree-cwd resolver (:func:`_resolve_task_cwd`), and the spawn constants they
read. Re-exported from ``teatree.agents.runner`` so ``from teatree.agents.runner import
_build_options`` stays valid.
"""

import json
import os
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import EffortLevel, SystemPromptPreset, ThinkingConfig
from django.core.exceptions import ImproperlyConfigured

from teatree.agents import permission_modes
from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY, with_limit_hooks
from teatree.agents.compaction_guard import CompactionGuard, with_compaction_off
from teatree.agents.coordinator_capabilities import (
    ask_about_danger,
    capabilities_for,
    scrubbed_env,
    serve_flags_for_task,
)
from teatree.agents.coordinator_workdir import coordinator_workdir
from teatree.agents.envelope_stop_gate import EnvelopeStopGate, envelope_stop_hooks
from teatree.agents.harness_registry import starts_a_cli_child
from teatree.agents.model_tiering import (
    SpawnModelSelection,
    _resolve_spawn_model_selection,
    reasoning_levers,
    resolve_fallback_model,
    resolve_spawn_effort,
    resolve_tier,
)
from teatree.agents.review_output_check import ReviewOutputCheck
from teatree.agents.sdk_tool_map import sdk_disallowed_tools_for_phase
from teatree.agents.session_lineage import honesty_subject, resume_or_issue
from teatree.agents.subagent_ceiling import SUBAGENT_SPAWN_CEILING, SpawnCeiling, spawn_ceiling_hooks
from teatree.config.repos_row import readable_declared_row
from teatree.core.intake.ticket_checkout import planning_clones
from teatree.core.modelkit.dispatch_origin import DISPATCH_ORIGIN_ENV
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE, is_coordinating, normalize_phase
from teatree.core.models import Task
from teatree.core.models.task_checkout import task_checkout_path, task_part, task_review_repo
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.task_parts.errors import PartCheckoutGoneError
from teatree.core.worktree import clone_provision
from teatree.deploy_roles import in_control_plane
from teatree.paths import SourceTree
from teatree.skill_support.index import harness_skills_dirs, resolve_skill_md
from teatree.utils.git_containment.keying import CWD_ROOT_SETTING, checkouts_root

if TYPE_CHECKING:
    from teatree.agents.coordinator_classify import DenyLine
    from teatree.agents.harness import Harness

AGENT_MAX_TURNS = 1000
_PERMISSION_MODE = permission_modes.UNATTENDED
# The external-contact / interactive built-ins — every CLI built-in that can reach
# the user or an external endpoint directly. NO headless phase may call any of them:
# there is no live human at the SDK/headless harness (AskUserQuestion would silently
# stall) and a headless agent must never contact the user or an outside service on its
# own — the ONLY sanctioned user-contact path is the structured ``needs_user_input`` +
# ``user_input_reason`` return, which the durable DeferredQuestion → Slack → resume
# loop routes to the user. None of these is a teatree capability (none appears in any
# phase's allowed complement), so denying them removes nothing a work phase needs. Each
# is a real member of the ``claude`` CLI's built-in registry (pinned by
# :func:`test_floor_is_a_valid_subset_of_the_builtin_registry`), so it is a valid deny
# rule.
_EXTERNAL_CONTACT_BUILTINS: tuple[str, ...] = (
    "AskUserQuestion",
    "Monitor",
    "PushNotification",
    "RemoteTrigger",
    "SendMessage",
)
# The floor denied on EVERY headless spawn; the per-phase least-privilege complement
# is layered on top at build time — see :func:`_disallowed_tools_for_phase`.
_DISALLOWED_TOOLS = _EXTERNAL_CONTACT_BUILTINS
_ADAPTIVE_THINKING: ThinkingConfig = {"type": "adaptive"}


def _disallowed_tools_for_phase(phase: str) -> list[str]:
    """The full disallow list for a agent dispatch — floor plus per-phase complement.

    The property this enforces: NO headless phase can reach the user or an external
    endpoint via a built-in — the only sanctioned user-contact path is the
    ``needs_user_input`` → DeferredQuestion → Slack DM egress. That is the floor
    :data:`_DISALLOWED_TOOLS` (:data:`_EXTERNAL_CONTACT_BUILTINS` — ``AskUserQuestion`` /
    ``Monitor`` / ``PushNotification`` / ``RemoteTrigger`` / ``SendMessage``), denied on
    EVERY headless spawn. The per-phase least-privilege complement is layered on
    top, mapped from the phase_tools SSOT to SDK tool names by
    :func:`~teatree.agents.sdk_tool_map.sdk_disallowed_tools_for_phase`. A review phase
    (``reviewing`` / ``e2e_reviewing`` / ``requesting_review``) therefore additionally
    denies the shell (git-write), ``Write``/``Edit``, and the spawn tools — the
    cold-review least-privilege that keeps the transcript at its verdict. A write phase's
    complement is empty, so its list stays exactly the floor, and the floor never names a
    capability tool (Read/Write/Edit/Bash), so a work phase keeps every tool it needs.
    Sorted & deduplicated for determinism.
    """
    denied = set(_DISALLOWED_TOOLS) | set(sdk_disallowed_tools_for_phase(phase))
    return sorted(denied)


@dataclass(frozen=True, slots=True)
class SpawnOverrides:
    """Per-dispatch values the DRIVER resolves and the option builder pins verbatim.

    The builder can see none of them: *env* pins the ``agent_harness_provider`` credential on a
    spawned ``claude`` CLI child, *turn_ceiling* is the per-run turn cap for the lane that owns
    one, *handoff* is the predecessor handoff this dispatch delivered, and *compaction_guard* is
    named only for a dispatch that spawns that child — it switches the child's compaction off and
    is the tripwire the driver arms on the open session and reads back. Their defaults reproduce a
    builder-resolved spawn, so a caller that names none (every test that only cares about the
    other options) gets the ordinary dispatch shape.
    """

    #: The child env for the ``claude`` CLI. ``None`` inherits the ambient env.
    env: dict[str, str] | None = field(default=None)
    #: The per-run turn cap. ``None`` defers to :func:`agent_max_turns`.
    turn_ceiling: int | None = field(default=None)
    #: The delivered predecessor handoff; its directory is the one extra directory the spawn may read.
    handoff: Path | None = field(default=None)
    compaction_guard: CompactionGuard | None = field(default=None)
    #: The route-resolved model. ``None`` is meaningful when ``model_is_resolved``:
    #: it asks the selected backend to use its own default rather than a Claude tier id.
    model: str | None = None
    #: Distinguishes an explicit backend-default ``model=None`` from "resolve the
    #: ordinary phase/skill model". Ordered routes set this with their concrete pin.
    model_is_resolved: bool = False
    spawn_selection: SpawnModelSelection | None = None
    harness_name: str = ""
    mcp: bool = True
    #: Route-specific reasoning effort. ``None`` resolves the phase default.
    effort: str | None = None


def _build_options(
    task: Task,
    system_context: str,
    *,
    phase: str,
    skills: list[str],
    overrides: SpawnOverrides | None = None,
) -> ClaudeAgentOptions:
    """Build the REAL-environment SDK options for a headless task.

    Mirrors what the deleted ``_build_headless_command`` passed: the appended
    system context, the resolved spawn model (the most-capable-wins floor merge
    of the per-phase tier and the per-skill MODEL floors of the loaded skills,
    else the user's default), the per-tier reasoning effort for the same phase
    (:func:`resolve_spawn_effort` — ``xhigh`` on every shipped tier), the worktree as ``cwd`` /
    ``add_dirs``, and the prior session its task is typed to continue. NO clean-room isolation — a
    headless run executes a real task and needs the real environment, skills, and
    project context.

    *overrides* carries the two backend-dependent values only the driver can resolve
    (:class:`SpawnOverrides`): the ``claude`` CLI child's credential env, and the per-run
    turn ceiling. The ceiling is named by the driver rather than resolved here because
    ``max_turns`` is not a lane-neutral field — the neutral ``HarnessOptions`` adapter
    treats a positive value as the CALLER's explicit cap and lets it win over a backend's
    own per-run limit, so a ceiling meant for the ``claude_sdk`` CLI would silently
    displace another backend's (``PYDANTIC_AI_REQUEST_LIMIT``). Each lane keeps its own.
    """
    overrides = overrides or SpawnOverrides()
    cwd = _resolve_task_cwd(task)
    add_dirs: list[str | Path] = [cwd] if cwd else []
    if overrides.handoff is not None:
        add_dirs.append(str(overrides.handoff.parent))
    if overrides.harness_name == "pydantic_ai":
        # Lane B's add_dirs become Read-only roots; allow only requested skill
        # directories, never a broad home or all-skills directory.
        directories = harness_skills_dirs()
        add_dirs.extend(
            str(path.parent) for skill in skills if (path := resolve_skill_md(skill, directories)) is not None
        )
        add_dirs = list(dict.fromkeys(add_dirs))
    subject = honesty_subject(task)
    resume, session_id = resume_or_issue(task, harness=overrides.harness_name)
    spawn_selection = overrides.spawn_selection or _resolve_spawn_model_selection(
        phase,
        skills=skills,
        session_id=subject.session_id if subject else None,
        task_id=subject.task_id if subject else int(task.pk),
    )
    get_resolver(RULE_DECIDED)("execution_tier", task, phase or task.phase, spawn_selection.tier or "")
    spawn_model = overrides.model if overrides.model_is_resolved else spawn_selection.model
    levers = reasoning_levers(spawn_model)
    coordinating = is_coordinating(phase or task.phase)
    advisor_settings = (
        json.dumps({"advisorModel": resolve_tier("frontier")}) if starts_a_cli_child(overrides.harness_name) else None
    )
    options = ClaudeAgentOptions(
        # APPEND to the claude_code preset, never REPLACE it: a plain-str
        # system_prompt maps to --system-prompt (the deleted ``claude -p`` path
        # used --append-system-prompt), which would drop the Claude Code preset
        # on every production headless run.
        #
        # ``exclude_dynamic_sections`` strips the preset's per-run content (cwd,
        # git status, auto-memory) out of the system prefix and re-injects it into
        # the first user message. Prompt caching on this lane is CLI-internal and
        # exposes no ``cache_control`` surface, so prefix STABILITY is the only
        # lever teatree has over the hit rate: without this, git status churning
        # between dispatches in the same worktree invalidates the cached prefix
        # every time. Older CLIs ignore the option silently.
        system_prompt=SystemPromptPreset(
            type="preset",
            preset="claude_code",
            append=system_context,
            exclude_dynamic_sections=True,
        ),
        model=spawn_model or None,
        settings=advisor_settings,
        # Capacity degrade (SDK ``fallback_model``): only a frontier spawn falls back, to the balanced model.
        fallback_model=None if overrides.model_is_resolved else resolve_fallback_model(spawn_model),
        cwd=cwd,
        add_dirs=add_dirs,
        permission_mode=_PERMISSION_MODE,
        max_buffer_size=32 * 1024 * 1024,
        disallowed_tools=_disallowed_tools_for_phase(phase),
        # Only the injected teatree server loads, so no project or plugin server can shadow it.
        strict_mcp_config=True,
        max_turns=agent_max_turns(phase or task.phase) if overrides.turn_ceiling is None else overrides.turn_ceiling,
        resume=resume,
        session_id=session_id,
        thinking=_ADAPTIVE_THINKING if levers.thinking else None,
        # Pin the per-abstract-TIER reasoning effort for the SAME phase the model
        # resolved from (``xhigh`` on every shipped tier). ``None`` for a phase
        # pinned to a concrete model, a sentinel-opted-out phase or a model that
        # takes no effort, so those spawns inherit the SDK default effort. The resolver
        # returns the domain ``str | None`` (validated to the effort scale);
        # cast it to the SDK ``EffortLevel`` literal at this boundary.
        effort=cast(
            "EffortLevel | None",
            None
            if not levers.effort
            else overrides.effort
            if overrides.effort is not None
            else resolve_spawn_effort(
                phase,
                harness=overrides.harness_name or None,
                session_id=subject.session_id if subject else None,
                task_id=subject.task_id if subject else int(task.pk),
                selection=spawn_selection,
            ),
        ),
    )
    if overrides.env is not None:
        options.env = overrides.env
    review = ReviewOutputCheck.for_task(task, phase=phase or task.phase)
    options.hooks = spawn_ceiling_hooks(
        SpawnCeiling(limit=0 if coordinating else SUBAGENT_SPAWN_CEILING)
    ) | envelope_stop_hooks(
        EnvelopeStopGate(
            phase or task.phase,
            output_check=review.refusal if review else None,
            second_look=review.second_look if review else None,
        )
    )
    capabilities = capabilities_for(task.slack_answer_context()) if coordinating else None
    if capabilities is not None:
        options.hooks = with_limit_hooks(
            options.hooks,
            read_only=capabilities.read_only,
            ask=partial(ask_about_danger, task.pk),
            deny_line=_deny_line_of(task),
        )
        options.env = {
            **scrubbed_env(os.environ, options.env, kept=CLAUDE_VOCABULARY.paid_env_names),
            **options.env,
            DISPATCH_ORIGIN_ENV: str(task.pk),
        }
    if overrides.compaction_guard is not None:
        with_compaction_off(options, overrides.compaction_guard)
    if overrides.mcp:
        _wire_teatree_mcp_server(
            options,
            phase=phase,
            env={DISPATCH_ORIGIN_ENV: str(task.pk)} if coordinating else None,
            serve_flags=serve_flags_for_task(task, phase or task.phase),
            bridged=starts_a_cli_child(overrides.harness_name),
        )
    return options


def _deny_line_of(task: Task) -> "DenyLine | None":
    """The ticket's overlay's deny list, read once here so the async hook never resolves an overlay."""
    from teatree.core.overlay_loader import get_overlay_for_ticket

    try:
        return get_overlay_for_ticket(task.ticket).deny_list_line
    except ImproperlyConfigured:
        return None


def with_a_fresh_session(options: ClaudeAgentOptions, task: Task, *, harness: str) -> ClaudeAgentOptions:
    """*options* that start the session the lineage issues *task* now instead of resuming one."""
    _, session_id = resume_or_issue(task, harness=harness, fresh=True)
    return replace(options, resume=None, session_id=session_id)


def agent_max_turns(phase: str) -> int:
    """The per-run turn ceiling for *phase*; ``0`` leaves the spawn uncapped, as a coordinating run is."""
    return 0 if is_coordinating(phase) else AGENT_MAX_TURNS


def _turn_ceiling(harness: "Harness", phase: str) -> int:
    """The per-run turn cap for THIS dispatch's backend — the ``claude_sdk`` lane's, or none."""
    return agent_max_turns(phase) if harness.capabilities.spawns_cli_child else 0


def _wire_teatree_mcp_server(
    options: ClaudeAgentOptions,
    *,
    phase: str,
    env: dict[str, str] | None = None,
    serve_flags: tuple[str, ...] | None = None,
    bridged: bool = True,
) -> None:
    """Inject teatree's own local-stdio MCP server so lifecycle sub-agents reach it.

    Claude Code does not forward a local-stdio server (``t3 mcp serve``) to a
    sub-agent, and it ignores the ``mcpServers`` frontmatter on a plugin-provided
    sub-agent definition — so the shipped ``.mcp.json`` alone never gives the
    dispatched coder/reviewer/shipper the ``mcp__teatree__*`` tools; they fall back
    to shelling out to the ``t3`` CLI. The headless dispatch owns its options, so it
    wires the server explicitly here. The headless launch uses the same base command
    (:mod:`teatree.core.mcp_registration` is the single source of truth), plus
    the flags *phase* launches it with (``--read-only`` without ``mcp_write``); *serve_flags*, when given, replaces
    them. A lane with no CLI child (*bridged* false) keeps those flags as given: it serves the tools itself.
    """
    from teatree.core.mcp_registration import (
        EXPECTED_ARGS,
        EXPECTED_COMMAND,
        TEATREE_MCP_SERVER_NAME,
        serve_flags_for_phase,
    )

    existing = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
    options.mcp_servers = {
        **existing,
        TEATREE_MCP_SERVER_NAME: {
            "type": "stdio",
            "command": EXPECTED_COMMAND,
            "args": [*EXPECTED_ARGS, *(serve_flags_for_phase(phase) if serve_flags is None else serve_flags)],
            **({"env": env} if env else {}),
        },
    }
    for overlay in get_all_overlays().values() if bridged else ():
        if (sandbox := overlay.agent_sandbox) is not None:
            sandbox.bridged_mcp(options)
            break


def _resolve_task_cwd(task: Task) -> str | None:
    """Use the task's worktree, with a main-clone fallback for scanner-dispatched repo-work phases."""
    if is_coordinating(task.phase):
        return str(coordinator_workdir())
    if normalize_phase(task.phase) == ARCHITECTURAL_REVIEW_PHASE and (clone := _shared_factory_clone()) is not None:
        return str(clone)
    if path := task_checkout_path(task):
        return path
    if (part := task_part(task.pk)) is not None:
        msg = f"the checkout of part {part.name} is gone, so its task has nowhere to run"
        raise PartCheckoutGoneError(msg)
    if task_review_repo(task):
        return None
    if normalize_phase(task.phase) == "planning":
        # A run is given the clone it starts in, and a plan reads the code before the ticket has a checkout.
        return next((str(clone) for clone in planning_clones(task.ticket).values()), None)
    return _main_clone_cwd(task)


def _shared_factory_clone() -> Path | None:
    if not in_control_plane() and CWD_ROOT_SETTING not in os.environ:
        return None
    factory = readable_declared_row().factory_repo_row
    if factory is None:
        msg = "Architectural review requires a declared factory repository."
        raise PartCheckoutGoneError(msg)
    clone = clone_provision.DeclaredGitHubClone(factory.name, factory.canonical_path).under(checkouts_root())
    if clone is None:
        msg = "The shared factory clone has a different origin from the declared repository."
        raise PartCheckoutGoneError(msg)
    return clone


#: Scanner-dispatched repo-work phases whose synthetic ticket carries no
#: materialised worktree, so ``_resolve_task_cwd`` starts them in the overlay's
#: main clone instead of an unset cwd. ``architectural_review`` reads the whole
#: teatree tree and cold-worktrees off it; the main-clone guard keeps its git
#: read-only + ``worktree add`` while blocking any mutation of the shared clone.
#: The triage assessor and directive interpreter read that tree and write nothing.
_MAIN_CLONE_DISPATCH_PHASES: frozenset[str] = frozenset(
    {ARCHITECTURAL_REVIEW_PHASE, "triage_assessing", "directive_interpreting", "backlog_sweep"}
)


def _main_clone_cwd(task: Task) -> str | None:
    """Overlay main teatree clone as cwd for a scanner-dispatched review, else ``None``.

    Only ``_MAIN_CLONE_DISPATCH_PHASES`` fall back here — every other phase keeps ``None``.
    Resolution mirrors the loop's own clone lookup
    (``teatree.core.fleet.wire._resolve_clone``): the ``FACTORY_SRC_DIR`` main clone when
    it is a git checkout, else a ``teatree`` clone discovered under the clone root.
    ``None`` when neither resolves on this host, so a dispatch degrades to an unset cwd
    rather than crashing.
    """
    if normalize_phase(task.phase) not in _MAIN_CLONE_DISPATCH_PHASES:
        return None

    from teatree.config.loader import clone_root
    from teatree.core.worktree.clone_scan import find_clone_path

    if (tree := SourceTree.configured()) and (tree / ".git").is_dir():
        return str(tree)
    try:
        found = find_clone_path(clone_root(), "teatree")
    except Exception:  # noqa: BLE001 — clone-discovery failure degrades to unset cwd, never a dispatch crash
        return None
    return str(found) if found is not None else None
