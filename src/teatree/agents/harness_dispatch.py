"""Per-dispatch harness selection, ordered skill routes, and provider binding."""

import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.agents.candidate_lane import declared_lane, lane_rejection, paid_fallback_rejection, route_lane
from teatree.agents.credential_owner import instance_window_over, route_credential_owner
from teatree.agents.credential_policy import (
    PAID_LANE_ROUTE,
    metered_route_allowed,
    outside_the_paid_order,
    paid_lanes,
    plans_re_arm_at,
)
from teatree.agents.dispatch_selection import (
    DispatchHarness,
    DispatchRequest,
    DispatchSelection,
    EligibleCandidate,
    SkillRouteSelection,
    tried_model_rejection,
)
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_provider import provider_under, resolved_provider_for_harness, route_provider
from teatree.agents.harness_registry import (
    HarnessRejection,
    HarnessSelection,
    HarnessSpec,
    NoAvailableHarnessError,
    UnknownHarnessError,
    assert_provider_valid_for_harness,
    resolve_harness_spec,
    select_harness,
)
from teatree.agents.model_tiering import (
    HARNESS_EFFORT_SCALE,
    SpawnModelSelection,
    _resolve_spawn_model_selection,
    resolve_phase_harness,
)
from teatree.agents.sdk_tool_map import phase_bars_write_tools
from teatree.agents.session_lineage import honesty_subject
from teatree.agents.skill_bundle import configured_lifecycle_skill
from teatree.agents.skill_routing import failed_candidates, resolve_skill_route
from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.config.agent_spawn import (
    EFFORT_SCALE,
    AgentConfig,
    AgentRouteCandidate,
    InvalidAgentConfigError,
    resolve_agent_config,
)
from teatree.config.registries import phase_harness_defaults
from teatree.core.cost import tier_rank
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.overlay_loader import OverlayConfigResolver
from teatree.credential_config import AllTokensExhaustedError
from teatree.deploy_roles import in_process_agent_refusal
from teatree.llm.credentials import CredentialError
from teatree.request_cache import request_scope
from teatree.skill_support.index import build_skill_index, harness_skills_dirs
from teatree.utils.secrets import AccountSourceError, SecretStoreError

if TYPE_CHECKING:
    from teatree.agents.harness import Harness
    from teatree.config import UserSettings
    from teatree.core.models import Task

logger = logging.getLogger(__name__)

#: The harness a subscription login and an Anthropic key sign for: the run's own model is read from its candidate.
_PLAN_HARNESS = AgentHarnessProvider.SUBSCRIPTION_OAUTH.harness.value


def task_overlay(task: "Task | None") -> str | None:
    if task is None:
        return None
    return task.ticket.overlay or None


def overlay_phase_candidates(task: "Task | None", phase: str | None) -> list[str]:
    """Return the ordered candidates declared by the task overlay for *phase*."""
    if task is None or phase is None or not task.ticket.overlay or not task.ticket.has_dispatchable_overlay():
        return []
    declared = OverlayConfigResolver.factory_phase_harness_candidates(task.ticket.overlay)
    for key, names in declared.items():
        if normalize_phase(key) == normalize_phase(phase) and isinstance(names, list):
            return [name for name in names if isinstance(name, str) and name]
    return []


def candidate_selection(
    context: HarnessBuildContext,
    candidates: list[str],
    *,
    model: str = "",
    tried: frozenset[tuple[str, str]] = frozenset(),
    config: AgentConfig | None = None,
) -> HarnessSelection | None:
    if not candidates:
        return None
    pinned = dict.fromkeys(resolve_phase_harness(candidate, context.phase, config=config) for candidate in candidates)
    rejected: list[HarnessRejection] = []
    for index, name in enumerate(pinned):
        eligible = _eligible_candidate(context, AgentRouteCandidate(name, model), tried=tried)
        if not isinstance(eligible, EligibleCandidate):
            rejected.extend(eligible)
            continue
        lane = declared_lane(eligible.selection.spec.capabilities, AgentRouteCandidate(name, ""))
        if outside_the_paid_order(lane, index=index, settings=context.settings, task=context.task):
            rejected.append(paid_fallback_rejection(name, rejected))
            continue
        return HarnessSelection(eligible.selection.spec, tuple(rejected))
    raise NoAvailableHarnessError(tuple(rejected))


def another_lane_can_dispatch(parked_lane: str) -> bool:
    """Whether the configured harness or a global route candidate could dispatch on a lane other than *parked_lane*."""
    settings = get_effective_settings(None)
    if parked_lane != TaskAttempt.Lane.METERED and _open_paid_selection(HarnessBuildContext(settings=settings)):
        return True
    routes = [
        (candidate, index)
        for policy in resolve_agent_config().skill_models.values()
        if isinstance(policy, tuple)
        for index, candidate in enumerate(policy)
    ]
    candidates = [(AgentRouteCandidate(settings.agent_harness, ""), None), *routes]
    return any(_dispatchable_off_lane(settings, candidate, parked_lane, index=index) for candidate, index in candidates)


def _dispatchable_off_lane(
    settings: "UserSettings", candidate: AgentRouteCandidate, parked_lane: str, *, index: int | None
) -> bool:
    try:
        spec = resolve_harness_spec(candidate.harness)
        provider = route_provider(HarnessBuildContext(settings=settings, model=candidate.model), candidate, spec)
    except (UnknownHarnessError, CredentialError, ValueError):
        return False
    lane = route_lane(spec.capabilities, provider if spec.allows_provider else None)
    if outside_the_paid_order(declared_lane(spec.capabilities, candidate), index=index or 0, settings=settings):
        return False
    if lane == parked_lane or instance_window_over(None, lane, now=timezone.now()) is not None:
        return False
    # The probe below names no task, so the in-process refusal of a task run is asked here.
    if not spec.capabilities.spawns_cli_child and in_process_agent_refusal(candidate.harness):
        return False
    return spec.unavailable_reason(HarnessBuildContext(settings=settings, model=candidate.model)) is None


def _registered_route_spec(
    context: HarnessBuildContext, candidate: AgentRouteCandidate
) -> tuple[HarnessSpec | None, tuple[HarnessRejection, ...]]:
    try:
        return resolve_harness_spec(candidate.harness), ()
    except UnknownHarnessError:
        try:
            select_harness(
                [candidate.harness],
                replace(context, model=candidate.model, provider=candidate.provider or ""),
            )
        except NoAvailableHarnessError as exc:
            return None, exc.rejected
        return None, ()


def _provider_name(provider: AgentHarnessProvider | None) -> str:
    return provider.value if provider is not None else ""


def _static_rejection(
    context: HarnessBuildContext, candidate: AgentRouteCandidate, floor_rank: int, *, pins: bool
) -> str | None:
    harness = candidate.harness
    if (effort := candidate.effort) is not None and effort not in HARNESS_EFFORT_SCALE.get(harness, EFFORT_SCALE):
        return f"effort {effort!r} is unsupported by harness {harness!r}"
    pinned = resolve_phase_harness(harness, context.phase, config=context.agent_config)
    if pins and context.phase in phase_harness_defaults() and pinned != harness:
        return f"phase {context.phase!r} is pinned to harness {pinned!r}"
    if tier_rank(candidate.tier or candidate.model) < floor_rank:
        return "model is below a loaded skill's scalar floor"
    return None


def _eligible_candidate(
    context: HarnessBuildContext,
    candidate: AgentRouteCandidate,
    *,
    tried: frozenset[tuple[str, str]] = frozenset(),
) -> EligibleCandidate | tuple[HarnessRejection, ...]:
    spec, registration_rejections = _registered_route_spec(context, candidate)
    if spec is None:
        return registration_rejections
    try:
        provider = route_provider(context, candidate, spec)
    except (CredentialError, ValueError) as exc:
        return (HarnessRejection(candidate.harness, str(exc)),)
    venue = _venue_context(context, candidate, provider)
    model = spec.concrete_model(venue)
    if rejection := tried_model_rejection(spec, venue, model, tried):
        return (rejection,)
    selection = _venue_selection(venue, spec, provider)
    if isinstance(selection, HarnessSelection):
        return EligibleCandidate(selection, provider, venue, model)
    return selection


def _venue_context(
    context: HarnessBuildContext, candidate: AgentRouteCandidate, provider: AgentHarnessProvider | None
) -> HarnessBuildContext:
    return replace(
        context,
        model=candidate.model,
        tier=candidate.tier or context.tier,
        provider=_provider_name(provider),
        account_owner=route_credential_owner(context.task),
    )


def _venue_selection(
    context: HarnessBuildContext, spec: HarnessSpec, provider: AgentHarnessProvider | None
) -> HarnessSelection | tuple[HarnessRejection, ...]:
    """The candidate's harness where this run would build it, or why it cannot run there; builds nothing."""
    if window := instance_window_over(context.task, route_lane(spec.capabilities, provider), now=timezone.now()):
        reason = f"{window.cause or 'quota'} window on lane {window.lane or 'ambient'!r} is active"
        return (HarnessRejection(spec.name, reason, retry_at=window.resets_at),)
    try:
        return select_harness([spec.name], context)
    except NoAvailableHarnessError as exc:
        return exc.rejected


_NO_USABLE_CREDENTIAL = "no usable credential in its pool"
_CLI_LANE_CLOSED = "an attempt on a Pydantic AI route failed, and its failure does not move to the CLI lane"


def falls_through_to_a_later_candidate(
    exc: AllTokensExhaustedError | SecretStoreError | CredentialError, *, later_candidate: Callable[[], bool]
) -> bool:
    """An unreadable account source or a known reset stops selection before considering another route."""
    if isinstance(exc, AccountSourceError):
        return False
    return not (isinstance(exc, AllTokensExhaustedError) and exc.earliest_reset is not None) and later_candidate()


def later_candidate_usable(
    task: "Task | None", *, phase: str | None, skills: list[str], held_pools: frozenset[int]
) -> bool:
    """Whether the route still selects a candidate once *held_pools* are left out; builds no harness."""
    overlay = task_overlay(task)
    context = HarnessBuildContext(
        task=task, phase=phase, settings=get_effective_settings(overlay), overlay=overlay or ""
    )
    try:
        selection = _skill_route_selection(
            context, skills=skills, phase_candidates=overlay_phase_candidates(task, phase), held_pools=held_pools
        )
    except NoAvailableHarnessError:
        return False
    return selection is not None


def _spawn_selection(task: "Task | None", phase: str, skills: list[str], config: AgentConfig) -> SpawnModelSelection:
    subject = honesty_subject(task) if task is not None else None
    task_id = subject.task_id if subject else int(task.pk) if task is not None else None
    session_id = subject.session_id if subject else None
    return _resolve_spawn_model_selection(phase, skills=skills, session_id=session_id, task_id=task_id, config=config)


def _with_the_runs_model(
    context: HarnessBuildContext,
    lanes: tuple[AgentRouteCandidate, ...],
    route: tuple[str, tuple[AgentRouteCandidate, ...]] | None,
    skills: list[str],
    config: AgentConfig,
) -> tuple[AgentRouteCandidate, ...]:
    """The paid order carrying the run's own model: the configured route's Claude candidate, else the phase tier."""
    own = next((candidate for candidate in (route[1] if route else ()) if candidate.harness == _PLAN_HARNESS), None)
    if own is None:
        selected = _spawn_selection(context.task, context.phase, skills, config) if context.phase else None
        model = (selected.model if selected else None) or ""
        own = AgentRouteCandidate(_PLAN_HARNESS, model, tier=selected.tier if selected else None)
    return tuple(replace(lane, model=own.model, tier=own.tier, effort=own.effort) for lane in lanes)


def _open_paid_selection(context: HarnessBuildContext) -> SkillRouteSelection | None:
    """The paid-order candidate a dispatch of *context* would run on now, or ``None``."""
    try:
        selection = _skill_route_selection(context, skills=[], phase_candidates=[])
    except (NoAvailableHarnessError, InvalidAgentConfigError):
        return None
    return selection if selection is not None and selection.source_skill == PAID_LANE_ROUTE else None


def paid_route_usable(task: "Task") -> bool:
    overlay = task_overlay(task)
    settings = get_effective_settings(overlay)
    context = HarnessBuildContext(task=task, phase=task.phase or None, settings=settings, overlay=overlay or "")
    return _open_paid_selection(context) is not None


def _configured_route(
    context: HarnessBuildContext, *, skills: list[str], phase_candidates: list[str], config: AgentConfig
) -> tuple[str, tuple[AgentRouteCandidate, ...]] | None:
    primary_skill = configured_lifecycle_skill(context.phase or "")
    return resolve_skill_route(
        config,
        # a phase that bars write tools is routed by its own lifecycle skill alone, never by a skill it requires
        [primary_skill] if context.phase and phase_bars_write_tools(context.phase) else skills,
        phase_candidates=phase_candidates,
        primary_skill=primary_skill,
        skill_index=lambda: build_skill_index(harness_skills_dirs()),
    )


def _floor_rank(skills: list[str], config: AgentConfig) -> int:
    skill_models = config.skill_models
    floors = [floor for skill in skills if isinstance((floor := skill_models.get(skill)), str)]
    return max((tier_rank(floor) for floor in floors), default=-1)


def _skill_route_selection(
    context: HarnessBuildContext,
    *,
    skills: list[str],
    phase_candidates: list[str],
    held_pools: frozenset[int] = frozenset(),
    tried: frozenset[tuple[str, str]] = frozenset(),
) -> SkillRouteSelection | None:
    """The paid order while it is open and can serve, else the one loaded skill's configured route."""
    config = context.agent_config or resolve_agent_config()
    context = replace(context, agent_config=config)
    configured = _configured_route(context, skills=skills, phase_candidates=phase_candidates, config=config)
    floor_rank = _floor_rank(skills, config)
    if lanes := paid_lanes(context.settings, task=context.task):
        paid = PAID_LANE_ROUTE, _with_the_runs_model(context, lanes, configured, skills, config)
        try:
            return _first_usable(context, paid, floor_rank=floor_rank, held_pools=held_pools, tried=tried)
        except NoAvailableHarnessError as exc:
            # A held paid lane is waited for; with none configured at all, the run waits on the plans as before.
            if any(rejection.retry_at is not None for rejection in exc.rejected):
                raise NoAvailableHarnessError((*exc.rejected, _waiting_on_the_plans())) from exc
    if configured is None:
        return None
    return _first_usable(context, configured, floor_rank=floor_rank, held_pools=held_pools, tried=tried)


def _first_usable(
    context: HarnessBuildContext,
    route: tuple[str, tuple[AgentRouteCandidate, ...]],
    *,
    floor_rank: int,
    held_pools: frozenset[int],
    tried: frozenset[tuple[str, str]],
) -> SkillRouteSelection:
    source_skill, candidates = route
    paid = source_skill == PAID_LANE_ROUTE
    failed = failed_candidates(context.task, source_skill, candidates)
    limited = context.task.attempts.venue_limited_candidates(source_skill) if context.task is not None else {}
    limited = {**limited, **dict.fromkeys(held_pools, _NO_USABLE_CREDENTIAL)}
    rejected: list[HarnessRejection] = []
    retries: list[SkillRouteSelection] = []
    cli_lane_closed = False
    for index, candidate in enumerate(candidates):
        declared = _registered_route_spec(context, candidate)[0]
        cli_lane_closed = cli_lane_closed or (
            index in failed and declared is not None and not declared.capabilities.falls_back_to_cli_lane
        )
        if cli_lane_closed and declared is not None and declared.capabilities.spawns_cli_child:
            rejected.append(HarnessRejection(candidate.harness, _CLI_LANE_CLOSED))
            continue
        if index in limited:
            rejected.append(HarnessRejection(candidate.harness, limited[index]))
            continue
        # A phase pin names the harness of a configured route; the paid order serves every phase.
        if reason := _static_rejection(context, candidate, floor_rank, pins=not paid):
            rejected.append(HarnessRejection(candidate.harness, reason))
            continue
        eligible = _eligible_candidate(context, candidate, tried=tried)
        if not isinstance(eligible, EligibleCandidate):
            rejected.extend(eligible)
            continue
        capabilities = eligible.selection.spec.capabilities
        position = None if paid else index
        if refused := lane_rejection(context, candidate, capabilities, configured_index=position, earlier=rejected):
            rejected.append(refused)
            continue
        passing = SkillRouteSelection(
            source_skill=source_skill,
            index=index,
            candidate=candidate,
            selection=HarnessSelection(eligible.selection.spec, tuple(rejected)),
            provider=eligible.provider,
            has_later_candidate=index + 1 < len(candidates),
            context=eligible.context,
            concrete_model=eligible.concrete_model,
        )
        if index not in failed:
            return passing
        retries.append(passing)
        rejected.append(HarnessRejection(candidate.harness, f"attempt {failed[index]} failed on this candidate"))
    if len(retries) == 1:
        return retries[0]
    raise NoAvailableHarnessError(tuple(rejected))


def _waiting_on_the_plans() -> HarnessRejection:
    retry_at = plans_re_arm_at(timezone.now())
    return HarnessRejection(_PLAN_HARNESS, "every subscription login is spent", retry_at=retry_at)


def _built_or_none(
    route: SkillRouteSelection, context: HarnessBuildContext, later_candidate: Callable[[], bool]
) -> "Harness | None":
    """The route candidate's harness, or ``None`` when its credential gap goes to a later candidate."""
    try:
        return route.selection.spec.factory(context)
    except (AllTokensExhaustedError, SecretStoreError) as exc:
        if not (route.has_later_candidate and falls_through_to_a_later_candidate(exc, later_candidate=later_candidate)):
            raise
        return None


@request_scope()
def select_dispatch_route(
    request: DispatchRequest,
    *,
    tried: frozenset[tuple[str, str]] = frozenset(),
    held_pools: frozenset[int] = frozenset(),
) -> DispatchSelection:
    """Select the harness and model without building a harness or starting a run."""
    task, phase, skills = request.task, request.phase, request.skills
    overlay = request.overlay or task_overlay(task)
    settings = get_effective_settings(overlay, confirmed=True) if request.confirmed else get_effective_settings(overlay)
    config = resolve_agent_config(confirmed=True) if request.confirmed else resolve_agent_config()
    context = HarnessBuildContext(
        task=task, phase=phase, settings=settings, overlay=overlay or "", agent_config=config, preview=request.confirmed
    )
    candidates = overlay_phase_candidates(task, phase)
    route = _skill_route_selection(
        context, skills=skills, phase_candidates=candidates, held_pools=held_pools, tried=tried
    )
    if route is not None:
        return DispatchSelection(
            route.selection, route.context, route.provider, route=route, model=route.concrete_model
        )

    configured = settings.agent_harness_provider
    assert_provider_valid_for_harness(settings.agent_harness, configured.value if configured is not None else None)
    spawn = _spawn_selection(task, phase, skills, config) if phase is not None else None
    if spawn is not None:
        context = replace(context, tier=spawn.tier)
    model = (spawn.model or "") if spawn else ""
    selection = candidate_selection(context, candidates, model=model, tried=tried, config=config)
    selected = _implicit_selection(context, settings, config, selection, spawn)
    if selected.default:
        _refuse_a_default_that_cannot_run(selected, tried=tried)
    return selected


def _implicit_selection(
    context: HarnessBuildContext,
    settings: "UserSettings",
    config: AgentConfig,
    selection: HarnessSelection | None,
    spawn: SpawnModelSelection | None,
) -> DispatchSelection:
    phase, task = context.phase, context.task
    default = selection is None
    if selection is None:
        name = resolve_phase_harness(settings.agent_harness, phase, config=config)
        selection = HarnessSelection(resolve_harness_spec(name))
    elif selection.rejected:
        logger.warning(
            "phase=%s dispatches harness candidate %s after rejecting %s",
            phase,
            selection.spec.name,
            "; ".join(map(str, selection.rejected)),
        )

    name = selection.spec.name
    provider = None
    if selection.spec.capabilities.metered_lane and not metered_route_allowed(settings, task=task):
        logger.warning(
            "phase=%s pins harness %s, which bills per token; a login can serve, so it rides plans", phase, name
        )
        selection = HarnessSelection(resolve_harness_spec(_PLAN_HARNESS), selection.rejected)
        provider = AgentHarnessProvider.SUBSCRIPTION_OAUTH
    elif selection.spec.allows_provider:
        provider = resolved_provider_for_harness(
            provider_under(settings, name, phase), name=name, scope=context.overlay, task=task
        )
    venue = replace(context, model=(spawn.model or "") if spawn else "", provider=_provider_name(provider))
    model = selection.spec.concrete_model(venue)
    return DispatchSelection(selection, context, provider, spawn=spawn, default=default, model=model)


def _refuse_a_default_that_cannot_run(selected: DispatchSelection, *, tried: frozenset[tuple[str, str]]) -> None:
    """The default passes the checks a route candidate passes before it is built."""
    harness, model = selected.pair
    spec = selected.selection.spec
    request_model = selected.spawn.model if selected.spawn is not None else None
    request = _venue_context(selected.context, AgentRouteCandidate(harness, request_model or ""), selected.provider)
    if rejection := tried_model_rejection(spec, request, model, tried):
        raise NoAvailableHarnessError((rejection,))
    venue = _venue_selection(replace(request, model=""), spec, selected.provider)
    if not isinstance(venue, HarnessSelection):
        raise NoAvailableHarnessError(venue)


def resolve_dispatch_harness(
    task: "Task | None" = None,
    *,
    phase: str | None = None,
    skills: list[str] | None = None,
    held_pools: frozenset[int] = frozenset(),
) -> DispatchHarness:
    """Resolve, build, and credential a dispatch from one stable selection."""
    selected = select_dispatch_route(DispatchRequest(task, phase, skills or []), held_pools=held_pools)
    route = selected.route
    if route is None:
        harness = selected.selection.spec.factory(selected.context)
    else:
        remaining = held_pools | {route.index}
        harness = _built_or_none(
            route,
            selected.context,
            partial(later_candidate_usable, task, phase=phase, skills=skills or [], held_pools=remaining),
        )
        if harness is None:
            return resolve_dispatch_harness(task, phase=phase, skills=skills, held_pools=remaining)
    return selected.built(harness, held_pools=held_pools)
