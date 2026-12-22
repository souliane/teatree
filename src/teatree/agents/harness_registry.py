"""Open harness backend registry — overlay-registrable transports + capability flags.

An overlay that needs another transport — a direct Anthropic Messages-API backend, an
enterprise cloud endpoint, a self-hosted model — registers it here.
:func:`register_harness` records a factory keyed by string name; the
``teatree.harnesses`` entry-point group lets an installed overlay package add one with
ZERO core edits. :func:`resolve_harness_spec` looks a name up. Every built-in enum value
(``claude_sdk`` / ``pydantic_ai``) is just a registry key, registered by
:mod:`teatree.agents.harness` at import.

The registry ALSO carries the per-backend :class:`HarnessCapabilities` — a typed flag
set (``hooks`` / ``mcp`` / ``cache_control`` / ``server_resume`` / ``structured_output``)
so dispatch code asks a harness what it supports instead of ``isinstance``-branching on
the concrete class, and an overlay can introspect a backend before selecting it.

:func:`select_harness` walks an ORDERED candidate list and returns the first registered
backend whose availability probe passes, keeping every rejection before it. It consults
probes only, never a factory, so falling through a candidate can never double-run a dispatch.
"""

import importlib.metadata
import logging
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from teatree.agents.harness_build_context import HarnessBuildContext, always_available, requested_model

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from teatree.agents.harness import Harness

logger = logging.getLogger(__name__)

#: The entry-point group an installed overlay package adds a harness under. The
#: value of each entry point is a zero-arg callable returning a :class:`HarnessSpec`.
HARNESS_ENTRY_POINT_GROUP = "teatree.harnesses"


@dataclass(frozen=True, slots=True)
class HarnessCapabilities:
    """The typed flag set the driver + doctors read instead of ``isinstance``-branching.

    Dispatch code and doctors ask a harness these questions instead of branching on the
    concrete class; an overlay introspects them before selecting a backend. Two categories:

    Capability flags — WHAT the backend supports:

    *   ``hooks`` — fires pre/post-tool hook events (the ``claude-agent-sdk`` lane does).
    *   ``mcp`` — drives MCP servers/toolsets; on unless a backend says otherwise, so the teatree server is wired.
    *   ``cache_control`` — can place explicit prompt-cache breakpoints with a TTL (the
        direct Anthropic Messages-API binding does; the OpenAI-compatible router does not).
    *   ``server_resume`` — resumes a prior session server-side (the SDK's ``--resume``).
    *   ``structured_output`` — enforces a schema-validated result envelope natively,
        rather than scraping the last JSON line of agent text.

    Dispatch-lane hints — HOW the driver routes it (typed fields the driver reads
    through the protocol's ``capabilities`` attribute):

    *   ``spawns_cli_child`` — spawns the bundled ``claude`` CLI child, so dispatch resolves
        the Layer-2 provider child env for it (only the ``claude_sdk`` backend does).
    *   ``falls_back_to_cli_lane`` — after an attempt on this backend failed, the route may move on to a backend that
        spawns the CLI child. The Pydantic AI routes say no: their refusal ends the attempt.
    *   ``metered_lane`` — the transport FIXES the run to the metered Layer-2 lane (the OpenAI-compatible backend
        BYOK or the native Anthropic key), unlike the ``claude_sdk`` subscription lane whose
        attribution is resolved from the explicit provider pin.
    """

    hooks: bool = False
    mcp: bool = True
    cache_control: bool = False
    server_resume: bool = False
    structured_output: bool = False
    spawns_cli_child: bool = False
    metered_lane: bool = False
    falls_back_to_cli_lane: bool = True


@dataclass(frozen=True, slots=True)
class HarnessSpec:
    """A registered harness backend — its factory, declared capabilities, and constraints.

    *factory* builds a :class:`~teatree.agents.harness.Harness` from a
    :class:`HarnessBuildContext`. *capabilities* is the backend's declared flag set.
    *valid_providers* is the set of ``AgentHarnessProvider`` values valid under this
    backend (the registry-declared constraint that mirrors, for the built-ins,
    ``AgentHarnessProvider.valid_for``, and lets an overlay backend declare its own).
    *unavailable_reason* is the side-effect-free availability probe: ``None`` when the
    backend can open for the context, otherwise why it cannot. It must answer the same
    within one dispatch, because the transport and its Layer-2 provider each consult it.
    *concrete_model* is the model id a run of the context calls, read from the context's settings.
    """

    name: str
    factory: "Callable[[HarnessBuildContext], Harness]"
    capabilities: HarnessCapabilities = field(default_factory=HarnessCapabilities)
    valid_providers: frozenset[str] = frozenset()
    allows_provider: bool = True
    unavailable_reason: "Callable[[HarnessBuildContext], str | None]" = always_available
    concrete_model: "Callable[[HarnessBuildContext], str]" = requested_model


@dataclass(frozen=True, slots=True)
class HarnessRejection:
    name: str
    reason: str
    retry_at: "datetime | None" = None
    held: bool = False

    def __str__(self) -> str:
        return f"{self.name}: {self.reason}"


@dataclass(frozen=True, slots=True)
class HarnessSelection:
    spec: HarnessSpec
    rejected: tuple[HarnessRejection, ...] = ()


class HarnessFallbackKind(StrEnum):
    """Provider failures for which replay on the next route is explicitly safe.

    Harness adapters translate only failures in this closed taxonomy. Protocol,
    schema, policy, and programmer errors must use their ordinary exception types
    so the dispatcher cannot turn a backend defect into a duplicate model call.
    """

    AUTH = "auth"
    QUOTA = "quota"
    QUOTA_EXHAUSTED = "quota_exhausted"
    ACCESS = "access"
    TRANSPORT = "transport"
    PROVIDER_5XX = "provider_5xx"


class HarnessFallbackError(RuntimeError):
    """A typed harness failure eligible for fallback only before side effects."""

    def __init__(
        self,
        message: str,
        *,
        kind: HarnessFallbackKind,
        side_effects_started: bool = False,
        agent_session_id: str = "",
    ) -> None:
        self.kind = kind
        self.side_effects_started = side_effects_started
        self.agent_session_id = agent_session_id
        super().__init__(message)


class UnknownHarnessError(LookupError):
    """The configured ``agent_harness`` names no registered backend.

    Raised at resolve time (not config-parse time — the config layer cannot see the
    agents-layer registry), so a typo or an overlay whose entry point failed to load
    surfaces as a recorded dispatch failure rather than a silent wrong transport.
    """


class NoAvailableHarnessError(UnknownHarnessError):
    """No candidate in an ordered list is registered and available; dispatch records it as one refusal."""

    def __init__(self, rejected: tuple[HarnessRejection, ...]) -> None:
        self.rejected = rejected
        super().__init__("No available harness among the candidates: " + "; ".join(map(str, rejected)))


class InvalidHarnessProviderError(ValueError):
    """The pinned ``agent_harness_provider`` is not valid under the resolved harness backend.

    The live harness↔provider constraint. Raised at dispatch resolution — the
    agents layer can consult the registry, the config layer cannot — from the registry's
    declared :attr:`HarnessSpec.valid_providers`, so an overlay-registered THIRD harness's
    provider constraint is enforced too. The closed-enum
    :meth:`~teatree.config.AgentHarnessProvider.valid_for` only knows the two built-ins;
    this backs it with the open registry so an enterprise backend can declare and
    enforce its own valid providers with zero core edits.
    """


_CLAUDE_SDK = "claude_sdk"
_REGISTRY: dict[str, HarnessSpec] = {}
_ENTRY_POINTS_LOADED = False
_LOADING = False
_LOAD_LOCK = threading.RLock()
#: The error type of each backend whose entry point failed to load; it stays missing until the worker restarts.
_UNLOADABLE: dict[str, str] = {}


def register_harness(spec: HarnessSpec) -> None:
    """Register a harness backend specification (last registration wins).

    The built-ins register at :mod:`teatree.agents.harness` import; an overlay adds one
    through the :data:`HARNESS_ENTRY_POINT_GROUP` entry point (see :func:`_load_entry_points`)
    or by calling this directly from its own setup.
    """
    _REGISTRY[spec.name] = spec


def resolve_harness_spec(name: str) -> HarnessSpec:
    """Return the :class:`HarnessSpec` registered under *name*, loading entry points first.

    Raises :class:`UnknownHarnessError` when no backend — built-in, overlay entry point,
    or programmatic registration — carries the name.
    """
    spec = _needed_backend(name)
    if spec is None:
        known = ", ".join(sorted(_REGISTRY)) or "(none)"
        msg = f"No harness registered under agent_harness={name!r}; registered: {known}"
        raise UnknownHarnessError(msg)
    return spec


def starts_a_cli_child(name: str) -> bool:
    """Whether the lane *name* runs the CLI child; a lane no backend carries, an unnamed one included, is taken to."""
    try:
        return resolve_harness_spec(name).capabilities.spawns_cli_child
    except UnknownHarnessError:
        return True


def _barred_reason(spec: HarnessSpec, context: HarnessBuildContext) -> str | None:
    if spec.name == _CLAUDE_SDK:
        return None
    if context.task is not None and (context.task.ticket.extra or {}).get("claude_only"):
        return "ticket is claude_only"
    return None


def select_harness(candidates: "Sequence[str]", context: HarnessBuildContext) -> HarnessSelection:
    """The first registered, available candidate, with every rejection before it in order.

    A candidate other than claude_sdk is also rejected for a ``claude_only`` ticket.

    Raises :class:`NoAvailableHarnessError` naming each rejection when none qualifies.
    """
    rejected: list[HarnessRejection] = []
    for name in candidates:
        spec = _needed_backend(name)
        if spec is None:
            rejected.append(HarnessRejection(name, "not registered"))
            continue
        if barred := _barred_reason(spec, context):
            rejected.append(HarnessRejection(name, barred))
            continue
        if context.model:
            from teatree.agents.skill_routing import RouteAvailabilityScope, route_availability
            from teatree.config.agent_spawn import AgentRouteCandidate

            availability = route_availability(
                RouteAvailabilityScope(context.overlay, context.phase or "", context.account_owner),
                AgentRouteCandidate(name, context.model, context.provider or None),
                lambda spec=spec: spec.unavailable_reason(context),
                preview=context.preview,
            )
            reason, retry_at, held = availability.reason, availability.retry_at, availability.held
        else:
            reason, retry_at, held = spec.unavailable_reason(context), None, False
        if reason is None:
            return HarnessSelection(spec=spec, rejected=tuple(rejected))
        rejected.append(HarnessRejection(name, reason, retry_at=retry_at, held=held))
    raise NoAvailableHarnessError(tuple(rejected))


def registered_harness_names() -> frozenset[str]:
    """Every registered harness name (built-ins + loaded overlay entry points)."""
    _load_entry_points()
    return frozenset(_REGISTRY)


def valid_providers_for(name: str) -> frozenset[str]:
    """The ``agent_harness_provider`` values valid under the harness registered as *name*.

    Reads the registry-declared :attr:`HarnessSpec.valid_providers` — the OPEN
    parallel of the closed-enum :meth:`~teatree.config.AgentHarnessProvider.valid_for`, so an
    overlay backend's own constraint is consulted. An unregistered *name* returns an empty
    set (unconstrained) rather than raising: the unknown-harness condition surfaces at real
    dispatch resolution (:class:`UnknownHarnessError`), not here.
    """
    try:
        return resolve_harness_spec(name).valid_providers
    except UnknownHarnessError:
        return frozenset()


def assert_provider_valid_for_harness(name: str, provider: str | None) -> None:
    """Raise :class:`InvalidHarnessProviderError` when *provider* is pinned but invalid under *name*.

    The live consumer of :attr:`HarnessSpec.valid_providers`. A ``None``/absent
    *provider* (the ambient-default, no explicit pin) always passes. An empty declared valid
    set (a harness that did not declare its providers) is treated as UNCONSTRAINED — declaring
    ``valid_providers`` is opt-in, so an under-declared overlay backend is never blocked.
    """
    if provider is None:
        return
    spec = resolve_harness_spec(name)
    if not spec.allows_provider:
        msg = f"agent_harness_provider must be unset when agent_harness={name!r} owns managed authentication"
        raise InvalidHarnessProviderError(msg)
    valid = spec.valid_providers
    if valid and provider not in valid:
        allowed = ", ".join(sorted(valid))
        msg = f"agent_harness_provider={provider!r} is not valid under agent_harness={name!r}; valid: {allowed}"
        raise InvalidHarnessProviderError(msg)


def _needed_backend(name: str) -> HarnessSpec | None:
    """The backend work asks for by *name*; asking for one that failed to load pages an operator."""
    _load_entry_points()
    spec = _REGISTRY.get(name)
    if spec is None and (error_type := _UNLOADABLE.get(name)):
        _announce_unloadable(name, error_type)
    return spec


def _announce_unloadable(name: str, error_type: str) -> None:
    """Paged once per reminder gap; like a provider refusal, the signal stays open until it is dismissed."""
    from teatree.core.factory.access_failure import AccessFailure, AccessKind, announce

    try:
        announce(
            AccessFailure(
                kind=AccessKind.MODEL_PROVIDER,
                refused=f"The agent backend {name} failed to load ({error_type})",
                effect="every task routed to that backend fails as not registered until the worker restarts",
                fix="repair the backend's package or entry point, then restart the worker",
                subject=f"backend:{name}",
            )
        )
    except Exception:
        logger.exception("The failure of agent backend %r to load could not be announced", name)


def _load_entry_points() -> None:
    """Load and register every ``teatree.harnesses`` entry point exactly once.

    Each entry point resolves to a zero-arg callable returning a :class:`HarnessSpec`;
    an already-registered name (a built-in) is not overridden by an entry point. A lookup that
    arrives while another thread is loading waits for it, so no lookup sees a half-filled
    registry; loading is memoised so repeated resolution never re-imports.
    """
    global _ENTRY_POINTS_LOADED, _LOADING  # noqa: PLW0603 — one-time memoised entry-point scan
    if _ENTRY_POINTS_LOADED:
        return
    with _LOAD_LOCK:
        if _ENTRY_POINTS_LOADED or _LOADING:
            return
        _LOADING = True
        try:
            for entry_point in importlib.metadata.entry_points(group=HARNESS_ENTRY_POINT_GROUP):
                try:
                    spec = entry_point.load()()
                except Exception as exc:
                    name = str(getattr(entry_point, "name", entry_point))
                    logger.exception("Agent backend %r failed to load; other backends still resolve", name)
                    _UNLOADABLE[name] = type(exc).__name__
                    continue
                _REGISTRY.setdefault(spec.name, spec)
        finally:
            _LOADING = False
        _ENTRY_POINTS_LOADED = True


def _reset_registry_for_test() -> None:
    """Drop entry-point-loaded state so a test can re-run the discovery path."""
    global _ENTRY_POINTS_LOADED  # noqa: PLW0603 — test-only reset of the memoised scan
    _ENTRY_POINTS_LOADED = False
    _UNLOADABLE.clear()
