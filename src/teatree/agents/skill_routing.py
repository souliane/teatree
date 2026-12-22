import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, ProgrammingError
from django.utils import timezone

from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate, SkillModelPolicy
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import AgentAccountRouteAvailability, AgentRouteAvailability, Task
from teatree.core.models.agent_route_availability import UNAVAILABLE_TTL, is_long_hold
from teatree.core.overlay_loader import get_all_overlays
from teatree.skill_support.deps import SkillIndex, resolve_requires
from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER

if TYPE_CHECKING:
    from django.db.models import Manager


class AmbiguousSkillRouteError(ValueError):
    pass


class ConflictingHarnessRoutingError(ValueError):
    pass


def resolve_skill_route(
    skill_models: AgentConfig | Mapping[str, SkillModelPolicy],
    loaded_skills: Iterable[str],
    *,
    phase_candidates: Sequence[str],
    primary_skill: str = "",
    skill_index: Callable[[], SkillIndex] | None = None,
) -> tuple[str, tuple[AgentRouteCandidate, ...]] | None:
    """The one loaded skill that routes this dispatch; an owner another owner requires yields to it."""
    config = skill_models if isinstance(skill_models, AgentConfig) else AgentConfig(skill_models=dict(skill_models))
    routes = {skill: route for skill in loaded_skills if (route := config.route(skill))}
    owners = sorted(routes)
    if primary_skill in owners:
        owners = [primary_skill]
    elif len(owners) > 1 and skill_index is not None:
        index = skill_index()
        required = {dep for owner in owners for dep in resolve_requires([owner], index) if dep != owner}
        owners = [owner for owner in owners if owner not in required]
    if len(owners) > 1:
        message = "multiple loaded skills own an ordered agent route: " + ", ".join(owners)
        raise AmbiguousSkillRouteError(message)
    if not owners:
        return None
    if phase_candidates:
        message = (
            f"skill {owners[0]!r} defines an ordered agent route while "
            "factory_phase_harness_candidates also owns routing"
        )
        raise ConflictingHarnessRoutingError(message)
    return owners[0], routes[owners[0]]


def failed_candidates(
    task: Task | None, source_skill: str, candidates: tuple[AgentRouteCandidate, ...]
) -> dict[int, int]:
    """Candidate index to the attempt that failed this task on it; an overlay may say what counts as a failure."""
    if task is None:
        return {}
    try:
        fallbacks = (overlay.route_fallback for overlay in get_all_overlays().values())
        fallback = next((hook for hook in fallbacks if hook is not None), None)
    except ImproperlyConfigured:
        fallback = None
    if fallback is not None:
        return fallback.failed_candidates(task, candidates)
    return task.attempts.failed_route_candidates(source_skill)


_FALLBACK_PATTERNS = (
    re.compile(r"\b(?:401|403|408|425|429|5\d\d)\b", re.IGNORECASE),
    re.compile(r"\b(?:auth(?:entication|orization)?|credential|quota|rate.?limit|token outage)\b", re.IGNORECASE),
    re.compile(r"\b(?:model access|access denied|not entitled|not available)\b", re.IGNORECASE),
    re.compile(r"\b(?:connection|transport|network|timed? out|timeout|temporarily unavailable)\b", re.IGNORECASE),
    re.compile(r"\b(?:could not start|failed to start|enoent)\b", re.IGNORECASE),
)


def runtime_fallback_reason(error: BaseException | str) -> str | None:
    text = str(error).strip()
    return text if text and any(pattern.search(text) for pattern in _FALLBACK_PATTERNS) else None


@dataclass(frozen=True, slots=True)
class RouteAvailabilityObservation:
    unavailable_reason: str | None
    observed_at: datetime
    retry_at: datetime


@dataclass(frozen=True, slots=True)
class RouteAvailability:
    """Why a route cannot serve its signing pool now, and when it may retry; a held route waits out a hold."""

    reason: str | None = None
    retry_at: datetime | None = None
    held: bool = False


class RouteHoldUnreadError(RuntimeError):
    """The durable hold of a route could not be read, so whether the route is held is unknown."""


type _AvailabilityKey = tuple[str, str, str, str, str, str]


@dataclass(frozen=True, slots=True)
class RouteAvailabilityScope:
    overlay: str
    phase: str = ""
    account_owner: str = ""

    def key(self, candidate: AgentRouteCandidate) -> _AvailabilityKey:
        return (
            self.overlay,
            candidate.harness,
            candidate.provider or "",
            candidate.model,
            normalize_phase(self.phase),
            self.account_owner,
        )


_MEMORY: dict[_AvailabilityKey, RouteAvailabilityObservation] = {}
_PERSISTENT_CHECKED: set[_AvailabilityKey] = set()
_LOCK = RLock()
# Shared availability probes cache locally. The signing pool reads credential holds from the control database.
_AVAILABLE_TTL = timedelta(minutes=10)
QUOTA_AUTH_HOLD = timedelta(hours=1)


def _hold_storage(
    key: _AvailabilityKey,
) -> tuple["Manager[AgentAccountRouteAvailability] | Manager[AgentRouteAvailability]", dict[str, str]]:
    overlay, harness, provider, model, phase, owner = key
    fields = {"overlay": overlay, "harness": harness, "provider": provider, "model": model, "phase": phase}
    if owner:
        return AgentAccountRouteAvailability.objects, {**fields, "account_owner": owner}
    return AgentRouteAvailability.objects, fields


def _persistent_observation(key: _AvailabilityKey) -> RouteAvailabilityObservation | None:
    """The durable observation of *key*, ``None`` once its absence is read; a failed read raises."""
    rows, lookup = _hold_storage(key)
    try:
        row = rows.filter(**lookup).first()
    except (OperationalError, ProgrammingError) as exc:
        message = f"route hold unreadable ({type(exc).__name__})"
        raise RouteHoldUnreadError(message) from exc
    if row is None:
        return None
    return RouteAvailabilityObservation(row.unavailable_reason or None, row.observed_at, row.retry_at)


def _persist(key: _AvailabilityKey, observation: RouteAvailabilityObservation) -> None:
    rows, lookup = _hold_storage(key)
    try:
        if observation.unavailable_reason:
            rows.update_or_create(
                **lookup,
                defaults={
                    "unavailable_reason": observation.unavailable_reason,
                    "observed_at": observation.observed_at,
                    "retry_at": observation.retry_at,
                },
            )
        else:
            rows.filter(**lookup).delete()
    except (OperationalError, ProgrammingError):
        return


def _is_long_hold(observation: RouteAvailabilityObservation) -> bool:
    return bool(observation.unavailable_reason) and is_long_hold(observation.observed_at, observation.retry_at)


def _shared_hold_applies(observation: RouteAvailabilityObservation, account_owner: str) -> bool:
    # Older credential holds use the shared key and belong to the instance for compatibility.
    return account_owner in {"", INSTANCE_ACCOUNT_OWNER} or not _is_long_hold(observation)


def _hold_was_cleared(key: _AvailabilityKey, observation: RouteAvailabilityObservation) -> bool:
    """A cached long hold is stale once its durable row is read gone (or a healthy probe); an unread row keeps it.

    Read only while a long hold is cached, so the healthy path stays DB-free.
    """
    if not _is_long_hold(observation):
        return False
    try:
        return _persistent_observation(key) is None
    except RouteHoldUnreadError:
        return False


@dataclass(frozen=True, slots=True)
class _AvailabilityRead:
    """One pool-scoped read of a route's observations; a preview reads and writes nothing back."""

    now: datetime
    preview: bool

    def cached(self, key: _AvailabilityKey) -> RouteAvailabilityObservation | None:
        observation = _MEMORY.get(key)
        if key[5] and (observation is None or observation.retry_at <= self.now):
            return self._remember(key, _persistent_observation(key))
        if observation is None and key not in _PERSISTENT_CHECKED:
            observation = self._remember(key, _persistent_observation(key))
            if not self.preview:
                _PERSISTENT_CHECKED.add(key)
        if observation is not None and _hold_was_cleared(key, observation):
            if not self.preview:
                _MEMORY.pop(key, None)
            return None
        return observation

    def _remember(
        self, key: _AvailabilityKey, observation: RouteAvailabilityObservation | None
    ) -> RouteAvailabilityObservation | None:
        if observation is not None and not self.preview:
            _MEMORY[key] = observation
        return observation

    def record(self, key: _AvailabilityKey, observation: RouteAvailabilityObservation) -> None:
        if not self.preview:
            _MEMORY[key] = observation
            _persist(key, observation)

    def decide(
        self, scope: RouteAvailabilityScope, candidate: AgentRouteCandidate, probe: Callable[[], str | None]
    ) -> RouteAvailability:
        now, owner = self.now, scope.account_owner
        if owner:
            scoped = self.cached(scope.key(candidate))
            if scoped is not None and scoped.retry_at > now and scoped.unavailable_reason:
                return RouteAvailability(scoped.unavailable_reason, scoped.retry_at, held=True)
        key = replace(scope, account_owner="").key(candidate)
        observation = self.cached(key)
        if observation is not None and observation.retry_at > now:
            if observation.unavailable_reason:
                if not _shared_hold_applies(observation, owner):
                    return RouteAvailability(probe())
                long_hold = _is_long_hold(observation)
                return RouteAvailability(
                    observation.unavailable_reason, observation.retry_at if long_hold else None, held=long_hold
                )
            # A process-local healthy result cannot prove the harness binary still exists.
            reason = probe()
            if reason:
                self.record(key, RouteAvailabilityObservation(reason, now, now + UNAVAILABLE_TTL))
            return RouteAvailability(reason)
        reason = probe()
        ttl = UNAVAILABLE_TTL if reason else _AVAILABLE_TTL
        self.record(key, RouteAvailabilityObservation(reason, now, now + ttl))
        return RouteAvailability(reason)


def route_availability(
    scope: RouteAvailabilityScope,
    candidate: AgentRouteCandidate,
    probe: Callable[[], str | None],
    *,
    preview: bool = False,
) -> RouteAvailability:
    """The one verdict on *candidate* for the signing pool of *scope*; an unread hold refuses it briefly.

    A *preview* records no observation, and raises :class:`RouteHoldUnreadError` on an unread hold.
    """
    now = timezone.now()
    with _LOCK:
        try:
            return _AvailabilityRead(now, preview).decide(scope, candidate, probe)
        except RouteHoldUnreadError as exc:
            if preview:
                raise
            return RouteAvailability(str(exc), retry_at=now + UNAVAILABLE_TTL)


def record_route_unavailable(
    scope: RouteAvailabilityScope,
    candidate: AgentRouteCandidate,
    reason: str,
    *,
    retry_after: timedelta | None = None,
) -> None:
    key = scope.key(candidate)
    now = timezone.now()
    observation = RouteAvailabilityObservation(reason, now, now + (retry_after or UNAVAILABLE_TTL))
    with _LOCK:
        current = _MEMORY.get(key)
        if current is None or current.observed_at <= now:
            _MEMORY[key] = observation
            _PERSISTENT_CHECKED.add(key)
            _persist(key, observation)


def clear_route_availability_cache() -> None:
    with _LOCK:
        _MEMORY.clear()
        _PERSISTENT_CHECKED.clear()
