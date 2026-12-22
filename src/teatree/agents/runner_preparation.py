"""Prompt, skill assurance, and options prepared before a headless turn opens."""

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions
from django.contrib.auth.models import AbstractBaseUser
from django.utils import timezone

from teatree.agents._runner_env import DispatchCredential, _overlay_scope, _provider_child_env, spawn_base_env
from teatree.agents._runner_options import SpawnOverrides, _build_options, _turn_ceiling
from teatree.agents.attempt_usage import AttemptUsage
from teatree.agents.compaction_guard import CompactionGuard
from teatree.agents.context_windows import configured_context_windows
from teatree.agents.credential_owner import credential_owner
from teatree.agents.dispatch_preflight import resolve_head_state
from teatree.agents.dispatched_child_env import capped_dispatch_env
from teatree.agents.harness import Harness
from teatree.agents.harness_dispatch import DispatchHarness, falls_through_to_a_later_candidate
from teatree.agents.harness_registry import (
    HarnessFallbackError,
    HarnessFallbackKind,
    InvalidHarnessProviderError,
    NoAvailableHarnessError,
    UnknownHarnessError,
)
from teatree.agents.landing_verification import record_landing_start
from teatree.agents.model_pin_guard import effective_model, model_pin_refusal
from teatree.agents.personal_credential import user_credential, user_pool
from teatree.agents.prompt import build_system_context, build_task_prompt, required_skill_delivery
from teatree.agents.pydantic_ai_resume import ResumedThread, UnreadableConversationCheckpointError
from teatree.agents.route_hold_park import park_on_timed_rejections
from teatree.agents.runner_interruption import _record_failure
from teatree.agents.skill_assurance import (
    SkillAssurance,
    assess_skill_dispatch,
    recover_truncated_inline_skills,
    skill_application_line,
)
from teatree.agents.skill_routing import AmbiguousSkillRouteError, ConflictingHarnessRoutingError
from teatree.agents.stage_skill_prompt import stage_skills_present
from teatree.agents.usage_window import maybe_park_for_active_window, park_task_on_all_exhausted, record_park
from teatree.config import AgentHarnessProvider
from teatree.config.agent_spawn import InvalidAgentConfigError
from teatree.config.write_authority import CONFIG_WRITE_PHASE_ENV
from teatree.core import overlay_loader
from teatree.core.autocompact_advisory import native_context_window
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE, normalize_phase
from teatree.core.models import LIMIT_PARKED_PREFIX, Task, TaskAttempt
from teatree.core.models.anthropic_token_usage import HEALTH_TTL
from teatree.core.review.architectural_review_measurement import measure_review_checkout
from teatree.core.worktree.ticket_branch import merge_the_target_in
from teatree.credential_config import AllTokensExhaustedError, TokenKind
from teatree.llm.credentials import CredentialError
from teatree.skill_support.loading import SkillLoadingPolicy
from teatree.utils.secrets import AccountPool, AccountSourceError, SecretStoreError

logger = logging.getLogger(__name__)


def credential_fallback_kind(error: CredentialError) -> HarnessFallbackKind:
    return HarnessFallbackKind.QUOTA if isinstance(error, AllTokensExhaustedError) else HarnessFallbackKind.AUTH


@dataclass(frozen=True, slots=True)
class PreparedRun:
    prompt: str
    options: ClaudeAgentOptions
    compaction_guard: CompactionGuard
    skill_assurance: SkillAssurance

    def with_review_checkout(self, cwd: str) -> "PreparedRun":
        original = Path(self.options.cwd).resolve() if self.options.cwd else None
        retained = [
            path
            for path in self.options.add_dirs or []
            if original is None or not Path(path).resolve().is_relative_to(original)
        ]
        options = replace(self.options, cwd=cwd, add_dirs=list(dict.fromkeys([cwd, *retained])))
        return replace(self, options=options)


@dataclass(frozen=True, slots=True)
class RunPaths:
    handoff: Path | None = None
    review_cwd: str | None = None


@dataclass(frozen=True, slots=True)
class Preflight:
    """Stage skills, dispatch backend, and bundle admitted before harness open."""

    stage_skills: list[str]
    dispatch: DispatchHarness
    skills: list[str]
    directions: tuple[str, ...] | None = None


def load_resume_thread(harness: Harness) -> ResumedThread | None:
    load = getattr(harness, "load_resume_thread", None)
    return load() if callable(load) else None


def _brief(task: Task, preflight: Preflight, *, lifecycle_skill: str, handoff: Path | None) -> tuple[str, str]:
    """The task prompt and system context."""
    untrusted = next(
        filter(None, (overlay.untrusted_text for overlay in overlay_loader.get_all_overlays().values())),
        None,
    )
    briefs = (
        untrusted.build_briefs
        if untrusted is not None
        else (lambda _task, build_prompt, build_system: (build_prompt(), build_system()))
    )

    skills, stage_skills = preflight.skills, preflight.stage_skills
    prompt, context = briefs(
        task,
        lambda: build_task_prompt(task, skills=skills, stage_skills=stage_skills, directions=preflight.directions),
        lambda: build_system_context(
            task, skills=skills, lifecycle_skill=lifecycle_skill, stage_skills=stage_skills, handoff=handoff
        ),
    )
    return prompt, context


def _native_compaction_env(env: dict[str, str] | None, dispatch: DispatchHarness) -> dict[str, str] | None:
    if dispatch.name != "claude_sdk":
        return env
    configured = configured_context_windows().get(dispatch.model)
    window = configured if configured is not None else native_context_window(dispatch.model)
    if window is None:
        return env
    child_env = dict(env or {})
    child_env["DISABLE_COMPACT"] = "0"
    child_env["DISABLE_AUTO_COMPACT"] = "0"
    child_env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(window)
    child_env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(100 * (window - 16_000) / window)
    return child_env


def _record_brief_start_head(task: Task, phase: str) -> None:
    if phase not in {"coding", "debugging"} or (state := resolve_head_state(task)) is None:
        return
    task.ticket.refresh_from_db(fields=["extra"])
    prior = (task.ticket.extra or {}).get("brief_start_heads") or {}
    if isinstance(prior, dict) and str(task.pk) in prior:
        return
    task.ticket.merge_extra(merge_into_dicts={"brief_start_heads": {str(task.pk): state.sha}})
    task.ticket.refresh_from_db(fields=["extra"])
    recorded = (task.ticket.extra or {}).get("brief_start_heads") or {}
    if recorded.get(str(task.pk)) != state.sha:
        message = f"dispatch head could not be recorded for task {task.pk}"
        raise RuntimeError(message)


def prepare_run(
    task: Task,
    preflight: Preflight,
    *,
    phase: str,
    handoff: Path | None,
    credential: DispatchCredential,
) -> PreparedRun:
    """Merge the target into the branch, then refuse an undelivered mandatory skill before creating billable options."""
    merge_the_target_in(task)
    skills = preflight.skills
    dispatch = preflight.dispatch
    lifecycle_skill = SkillLoadingPolicy.lifecycle_for_phase(phase)
    prompt, system_context = _brief(task, preflight, lifecycle_skill=lifecycle_skill, handoff=handoff)
    stage_present = stage_skills_present(task, skills, configured=preflight.stage_skills)
    required_inline, required_explicit = required_skill_delivery(
        task.phase,
        skills,
        lifecycle_skill=lifecycle_skill,
        stage_skills=stage_present,
        overlay=task.ticket.overlay or None,
    )
    required_inline, required_explicit, load_directive = recover_truncated_inline_skills(
        required_inline=required_inline,
        required_explicit=required_explicit,
        rendered_context=system_context,
    )
    if load_directive:
        prompt = f"{load_directive}\n\n{prompt}"
    assurance = assess_skill_dispatch(
        skills=skills,
        required_inline=required_inline,
        required_explicit=required_explicit,
        rendered_context=f"{system_context}\n{prompt}",
    )
    if assurance["requested"]:
        prompt = f"{prompt}\n\n{skill_application_line(assurance['requested'])}"
    options = _build_options(
        task,
        system_context,
        phase=phase,
        skills=skills,
        overrides=SpawnOverrides(
            env=_native_compaction_env(credential.env, dispatch),
            turn_ceiling=_turn_ceiling(dispatch.harness, phase or task.phase),
            handoff=handoff,
            compaction_guard=None,
            model=dispatch.model,
            spawn_selection=dispatch.spawn_selection,
            model_is_resolved=dispatch.route_candidate_index is not None,
            harness_name=dispatch.name,
            mcp=dispatch.harness.capabilities.mcp,
            effort=dispatch.effort,
        ),
    )
    if normalize_phase(phase or task.phase) == ARCHITECTURAL_REVIEW_PHASE:
        prompt = f"{prompt}\n\n{measure_review_checkout(task, options.cwd)}"
    _record_brief_start_head(task, phase)
    record_landing_start(task, phase=phase)
    return PreparedRun(prompt, options, CompactionGuard(), assurance)


@dataclass(frozen=True, slots=True)
class _ChildEnvDispatch:
    lane: str = ""
    phase: str = ""
    route_candidate: bool = False
    later_candidate: Callable[[], bool] = bool


_DEFAULT_CHILD_ENV_DISPATCH = _ChildEnvDispatch()


def _admission_park_or_child_env(
    task: Task,
    harness: Harness,
    provider: AgentHarnessProvider | None,
    *,
    context: _ChildEnvDispatch = _DEFAULT_CHILD_ENV_DISPATCH,
) -> DispatchCredential | TaskAttempt:
    """The usage-window admission guard, then the child-env resolution: one early-return seam."""
    admission_park = maybe_park_for_active_window(task, lane=context.lane)
    if admission_park is None:
        for overlay in overlay_loader.get_all_overlays().values():
            if (sandbox := overlay.agent_sandbox) is not None:
                admission_park = sandbox.capacity_park(task, harness)
                break
    return admission_park or _resolve_child_env_or_failure(task, harness, provider, context=context)


def _resolve_child_env_or_failure(
    task: Task,
    harness: Harness,
    provider: AgentHarnessProvider | None,
    *,
    context: _ChildEnvDispatch = _DEFAULT_CHILD_ENV_DISPATCH,
) -> DispatchCredential | TaskAttempt:
    """Resolve the ``claude`` CLI child env for a :class:`~teatree.agents.harness.ClaudeSdkHarness` dispatch."""
    owner = credential_owner(task)
    if refusal := owner.refusal:
        return _record_failure(task, error=refusal)  # no-usage: refused before dispatch
    if owner.user is not None:
        return _user_dispatch_credential(task, harness, user_pool(owner.key, provider), owner.user, context)
    if not harness.capabilities.spawns_cli_child:
        return DispatchCredential(
            env={CONFIG_WRITE_PHASE_ENV: task.phase},
            account=str(getattr(harness, "routed_account", "")),
            pool=AccountPool.for_selection(TokenKind.API_KEY if harness.capabilities.metered_lane else ""),
        )
    # The SDK spawns the ``claude`` CLI child; keep the same provisioning gate
    # the ``claude -p`` runner used.
    if shutil.which("claude") is None:
        if context.route_candidate:
            message = "claude is not installed"
            raise HarnessFallbackError(message, kind=HarnessFallbackKind.TRANSPORT)
        return _record_failure(
            task, error="claude is not installed"
        )  # no-usage: the CLI is absent, so nothing was dispatched
    try:
        resolved = _provider_child_env(provider, scope=_overlay_scope(task), skipping=task.attempts.refused_logins())
    except (CredentialError, SecretStoreError) as exc:
        return _park_or_refuse_credential_gap(task, exc, context)
    return replace(resolved, env=capped_dispatch_env(task, resolved.env))


def _park_or_refuse_credential_gap(
    task: Task, exc: CredentialError | SecretStoreError, context: _ChildEnvDispatch
) -> TaskAttempt:
    """A drained or held pool and an unreadable store park; another route candidate takes any other gap, else FAILED."""
    falls_through = falls_through_to_a_later_candidate(exc, later_candidate=context.later_candidate)
    if isinstance(exc, AllTokensExhaustedError) and not falls_through:
        return park_task_on_all_exhausted(task, resets_at=exc.earliest_reset, lane=context.lane)
    if context.route_candidate and not isinstance(exc, AccountSourceError):
        kind = HarnessFallbackKind.TRANSPORT if isinstance(exc, SecretStoreError) else credential_fallback_kind(exc)
        raise HarnessFallbackError(str(exc), kind=kind) from exc
    if isinstance(exc, SecretStoreError):
        reason = f"{LIMIT_PARKED_PREFIX}the secret store could not be read for the routed credential"
        return record_park(task, reason=reason, not_before=timezone.now() + HEALTH_TTL)
    logger.warning("Refusing dispatch for task %s: %s", task.pk, exc)
    return _record_failure(task, error=str(exc))  # no-usage: the credential gap is pre-dispatch — no turn billed


def _user_dispatch_credential(
    task: Task,
    harness: Harness,
    pool: AccountPool,
    user: AbstractBaseUser,
    context: _ChildEnvDispatch,
) -> DispatchCredential | TaskAttempt:
    """User-started work rides the user's own credential on a CLI harness; anything else is a terminal refusal.

    Never a ``HarnessFallbackError``: a later route candidate retrying user work is how the instance credential
    would end up serving it.
    """
    if not harness.capabilities.spawns_cli_child:
        message = (
            f"{task.ticket.requested_by} started this ticket: user-started work runs only on a harness that carries "
            f"the user's own credential, and {type(harness).__name__} does not"
        )
        return _record_failure(task, error=message)  # no-usage: refused before the harness opened
    try:
        credential = user_credential(user, pool, skipping=task.attempts.refused_logins())
    except AllTokensExhaustedError as exc:
        return park_task_on_all_exhausted(
            task, resets_at=exc.earliest_reset, lane=context.lane, usage=AttemptUsage(pool=pool)
        )
    except (CredentialError, SecretStoreError) as exc:
        logger.warning("Refusing dispatch for task %s: %s", task.pk, exc)
        return _record_failure(task, error=str(exc))  # no-usage: the credential gap is pre-dispatch
    env = capped_dispatch_env(task, credential.child_env(spawn_base_env()))
    return DispatchCredential(env=env, account=credential.routed_pass_path, pool=pool)


def resolve_backend_or_failure(task: Task, resolve: Callable[[], DispatchHarness]) -> DispatchHarness | TaskAttempt:
    try:
        dispatch = resolve()
    except NoAvailableHarnessError as exc:
        parked = park_on_timed_rejections(task, exc.rejected)
        return parked or _record_failure(task, error=str(exc))  # no-usage: no candidate opened, so no turn billed
    except (AllTokensExhaustedError, SecretStoreError) as exc:
        return _park_or_refuse_credential_gap(task, exc, _ChildEnvDispatch(lane=TaskAttempt.Lane.METERED))
    except (
        NotImplementedError,
        UnknownHarnessError,
        InvalidHarnessProviderError,
        CredentialError,
        AmbiguousSkillRouteError,
        ConflictingHarnessRoutingError,
        InvalidAgentConfigError,
        UnreadableConversationCheckpointError,
    ) as exc:
        return _record_failure(task, error=str(exc))  # no-usage: an unimplemented/unresolvable backend never ran
    if (pin := model_pin_refusal(effective_model(dispatch))) is not None:
        logger.warning("Refusing dispatch for task %s: %s", task.pk, pin)
        return _record_failure(task, error=pin)  # no-usage: refused before the harness opened — no turn billed
    return dispatch
