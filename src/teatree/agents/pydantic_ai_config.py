"""Config + model/provider builders for the ``pydantic_ai`` harness backend.

Split out of :mod:`teatree.agents.harness` (module-health LOC cap): the pure config types
(the OpenAI-compatible backend knobs, the model-construction bundle, the binding, the
per-backend capability constants) and the two provider/model builders. They depend on neither
the ``Harness`` protocol nor the registry-resolution glue, so they live below the harness
module with no import cycle. Re-exported from ``teatree.agents.harness`` for back-compat.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, cast

import httpx2
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic_ai.models import Model
from pydantic_ai.models.openai import ReasoningEffort
from pydantic_ai.profiles.anthropic import ANTHROPIC_THINKING_EFFORT_MAP, resolve_anthropic_effort
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from teatree.agents.context_windows import configured_context_windows
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_options import HarnessOptions
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.lane_b.isolated_shell import IsolatedShell
from teatree.agents.model_tiering import DEFAULT_TIER, reasoning_levers, resolve_tier
from teatree.agents.pydantic_ai_steering import SteerablePydanticAiSession
from teatree.agents.pydantic_ai_turn import SessionRun
from teatree.config.extra_headers import (
    EXTRA_HEADERS_SETTING,
    UNLISTED_HEADER_REFUSAL,
    carries_unlisted_header,
    listed_headers,
)
from teatree.llm.credentials import AnthropicApiKeyCredential, Credential
from teatree.llm.openai_compatible import OpenAICompatibleCredential, resolve_openai_compatible_backend

#: The largest per-request output ceiling every Claude tier model accepts; the API rejects a higher ``max_tokens``.
PYDANTIC_AI_MAX_TOKENS: Final[int] = 64000
PYDANTIC_AI_REQUEST_LIMIT: Final[int] = 3000

if TYPE_CHECKING:
    from teatree.config import UserSettings

# The dispatch-lane header. Rides every ``pydantic_ai`` request as
# ``x-lane: <factory|eval|bulk>`` so the endpoint's analytics — and any routing rule
# keying on it — can tell the three call-site lanes apart: the headless factory
# dispatch (``factory``), the eval CI job (``eval``), and a secondary overlay's cheap
# bulk legs (``bulk``). The value is the DB-home ``openai_compatible_lane`` setting,
# resolved SYNCHRONOUSLY in :func:`resolve_harness`.
_X_LANE_HEADER = "x-lane"
LANE_FACTORY = "factory"
LANE_EVAL = "eval"
ANTHROPIC_CACHE_TTL = "5m"
ANTHROPIC_CACHE_TTL_SECONDS = int(ANTHROPIC_CACHE_TTL.removesuffix("m")) * 60
#: The placeholder an ``openai_compatible_extra_headers`` value may carry; each run substitutes its session id.
SESSION_PLACEHOLDER = "{session}"


class PydanticAiBinding(StrEnum):
    """Which model binding the ``pydantic_ai`` harness constructs.

    *   :attr:`ROUTER` (default) — an ``OpenAIChatModel`` against the configured
        OpenAI-compatible endpoint. Prompt-cache semantics are opaque behind that
        surface, so ``cache_control`` is unreachable.
    *   :attr:`NATIVE_ANTHROPIC` — a native ``pydantic_ai`` Anthropic model against the
        direct Messages API (``agent_harness_provider=anthropic_api``), where explicit
        ``cache_control`` breakpoints ARE reachable. The cheapest path to real caching
        without a third harness class — one branch in ``_resolve_model``.
    """

    ROUTER = "router"
    NATIVE_ANTHROPIC = "native_anthropic"


#: The OpenAI-compatible binding's capabilities: MCP toolsets; no hooks port yet,
#: no server-side resume (client-side thread reseed), no reachable cache-control (opaque router
#: surface), and no schema-enforced structured output (the lane scrapes the last JSON line of
#: agent text, it does not enforce a result schema). Dispatch-lane hints: the
#: metered lane, no bundled CLI child (the credential resolves in-process).
PYDANTIC_AI_ROUTER_CAPABILITIES = HarnessCapabilities(
    hooks=False,
    mcp=True,
    cache_control=False,
    server_resume=False,
    structured_output=False,
    spawns_cli_child=False,
    metered_lane=True,
    falls_back_to_cli_lane=False,
)
#: The native Anthropic Messages-API binding's capabilities: the router set
#: PLUS reachable ``cache_control`` breakpoints (still no schema-enforced structured output).
#: Same dispatch-lane hints (metered, no child).
PYDANTIC_AI_NATIVE_CAPABILITIES = HarnessCapabilities(
    hooks=False,
    mcp=True,
    cache_control=True,
    server_resume=False,
    structured_output=False,
    spawns_cli_child=False,
    metered_lane=True,
    falls_back_to_cli_lane=False,
)


class NativeAnthropicUnavailableError(RuntimeError):
    """The native Anthropic binding was selected but ``pydantic-ai-slim[anthropic]`` is absent."""


@dataclass(frozen=True)
class OpenAICompatibleLaneConfig:
    """The generic OpenAI-compatible backend's per-dispatch knobs.

    Bundled into one cohesive config object (composition) so the harness
    constructor stays narrow, and — critically — so ALL of these DB-home settings
    are resolved SYNCHRONOUSLY by :func:`resolve_harness` before the async
    ``open`` runs (a ``get_effective_settings`` read from inside the ``asyncio.run``
    event loop fails safe to defaults under Django's async-unsafe guard).

    *   ``lane`` — the ``x-lane`` header (``factory`` | ``eval`` | ``bulk``).
    *   ``request_limit`` — the per-run sequential-request cap; ``None``/``<= 0``
        leaves the run uncapped.
    *   ``base_url`` — the ``openai_compatible_base_url`` endpoint. Empty falls back
        to the ``OPENAI_COMPATIBLE_BASE_URL`` env var, then fails loud: teatree never
        guesses an endpoint.
    *   ``credential_entry`` — the NAME of the credential-store entry the API key is
        read from (``openai_compatible_credential_entry``), never a key value.
        ``None`` means the credential resolves from ``OPENAI_COMPATIBLE_API_KEY``
        alone (or fails loud naming the setting).
    *   ``model`` — the ``openai_compatible_model`` id an unpinned teatree-native
        dispatch normalises UP to; ``None`` keeps the ``pydantic_ai_tier_models()``
        default for the dispatch's abstract tier.
    *   ``extra_headers`` — the ``openai_compatible_extra_headers`` map every request carries
        beside ``x-lane``; :data:`SESSION_PLACEHOLDER` in a value becomes the run's session id. A header off
        :data:`~teatree.config.extra_headers.ALLOWED_EXTRA_HEADERS` is refused here, so no construction sends one.
    """

    lane: str = LANE_FACTORY
    request_limit: int | None = None
    base_url: str = ""
    credential_entry: str | None = None
    model: str | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        headers = dict(self.extra_headers)
        if carries_unlisted_header(EXTRA_HEADERS_SETTING, headers):
            raise ValueError(UNLISTED_HEADER_REFUSAL)
        object.__setattr__(self, "extra_headers", MappingProxyType(headers))


@dataclass(frozen=True, slots=True)
class PydanticAiModelConfig:
    """How :class:`PydanticAiHarness` builds its model + session (composition).

    Bundles the model-construction knobs into one config object so the harness
    constructor stays narrow:

    *   ``backend`` — the generic OpenAI-compatible backend's per-dispatch knobs
        (:class:`OpenAICompatibleLaneConfig`), used by the router binding.
    *   ``binding`` — the generic OpenAI-compatible backend vs native Anthropic Messages
        API (``agent_harness_provider=anthropic_api``), selected by
        :func:`resolve_harness` from the provider.
    *   ``max_tokens`` — the per-request output-token ceiling. Binding-AGNOSTIC (``max_tokens``
        is a base ``ModelSettings`` key both bindings honour), so it lives here rather than on
        the router-only :class:`OpenAICompatibleLaneConfig`. Resolved SYNCHRONOUSLY by :func:`resolve_harness`
        to :data:`PYDANTIC_AI_MAX_TOKENS`.
    *   ``tier`` — the winning abstract spawn tier, preserved when tiers share a concrete model id.
    *   ``session_factory`` — builds the session over the opened agent. A route that accounts for its own requests
        passes a :class:`~teatree.agents.pydantic_ai_steering.SteerablePydanticAiSession` subclass, so the driver
        still steers, follows up and parks it.
    *   ``transport`` — the HTTP transport both bindings send through; absent in production, set by a test so a
        whole run drives a provider's real client with no network.
    *   ``isolated_shell`` — where the run's shell commands execute, resolved with the rest of this config; ``None``
        runs them in this process.
    *   ``task_id`` — the task the run serves; its teatree MCP tools act under that task's grant and no other.
    *   ``anthropic_credential`` — the ROUTED metered-key credential the NATIVE Anthropic
        binding authenticates with, carrying the per-account ``pass`` entry the
        ``anthropic_api_key_pass_paths`` selector picked. It holds a store PATH, never a key
        value: the secret is read lazily by :func:`resolve_native_anthropic_model` inside
        ``open``. It MUST be resolved SYNCHRONOUSLY by :func:`resolve_harness` for the same
        reason every other field here is — the selector reads ``ConfigSetting`` /
        ``AnthropicTokenUsage`` rows, and a Django ORM read from inside the ``asyncio.run``
        event loop raises ``SynchronousOnlyOperation``. ``None`` leaves the credential
        unrouted (``ANTHROPIC_API_KEY`` from the environment alone).
    """

    backend: OpenAICompatibleLaneConfig = field(default_factory=OpenAICompatibleLaneConfig)
    binding: PydanticAiBinding = PydanticAiBinding.ROUTER
    max_tokens: int | None = None
    tier: str | None = None
    anthropic_credential: Credential | None = None
    context_windows: Mapping[str, int] = field(default_factory=dict)
    session_factory: Callable[..., SteerablePydanticAiSession] = SteerablePydanticAiSession
    transport: httpx2.AsyncBaseTransport | None = None
    task_id: int | None = None
    isolated_shell: IsolatedShell | None = None

    @classmethod
    def from_settings(
        cls,
        settings: "UserSettings",
        *,
        binding: PydanticAiBinding,
        context: HarnessBuildContext,
        anthropic_credential: Credential | None = None,
        isolated_shell: IsolatedShell | None = None,
    ) -> "PydanticAiModelConfig":
        """The one place every ``pydantic_ai`` route's knobs are read from the resolved *settings*, synchronously."""
        return cls(
            binding=binding,
            max_tokens=PYDANTIC_AI_MAX_TOKENS,
            tier=context.tier,
            anthropic_credential=anthropic_credential,
            task_id=context.task.pk if context.task is not None else None,
            isolated_shell=isolated_shell,
            context_windows=configured_context_windows(),
            backend=OpenAICompatibleLaneConfig(
                lane=settings.openai_compatible_lane,
                request_limit=PYDANTIC_AI_REQUEST_LIMIT,
                base_url=settings.openai_compatible_base_url,
                credential_entry=settings.openai_compatible_credential_entry or None,
                model=settings.openai_compatible_model or None,
                extra_headers=dict(settings.openai_compatible_extra_headers),
            ),
        )


def native_anthropic_model_name(options: HarnessOptions) -> str:
    """The Anthropic Messages-API model id for the native binding.

    An explicit ``options.model`` passes through unchanged (a Claude dash-form id is a valid
    Anthropic Messages-API model). An UNPINNED dispatch falls back to the default tier's
    CONCRETE Claude id (:func:`resolve_tier` — the ``balanced`` tier's catalog entry).

    Critically it must NOT go through :func:`~teatree.agents.model_tiering.resolve_pydantic_ai_model`,
    which normalises an unpinned id UP to the configured OpenAI-compatible model id. That id is
    meaningless to the direct Anthropic Messages API (it would 404 the request) — the normalise-UP
    step belongs ONLY to the OpenAI-compatible binding, never this native path.
    """
    return options.model or resolve_tier(DEFAULT_TIER)


def resolve_native_anthropic_model(
    options: HarnessOptions,
    credential: Credential | None = None,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> Model:
    """Construct the direct Anthropic Messages-API model — the cache_control path.

    The one branch that makes real ``cache_control`` reachable: a native ``pydantic_ai``
    Anthropic model authenticated with the metered Anthropic API key, instead of the
    OpenAI-compatible router client. ``pydantic_ai``'s Anthropic binding is an OPTIONAL
    dependency (``pydantic-ai-slim[anthropic]``); it is imported lazily so a router-only
    install never pays for it, and its absence fails LOUD with the install hint only when
    this binding is actually selected — the same late-fail contract the OpenAI-compatible
    credential uses. The model id is :func:`native_anthropic_model_name`.

    *credential* is the ROUTED metered credential :func:`resolve_harness` resolved
    synchronously (``PydanticAiModelConfig.anthropic_credential``) — it carries the
    per-account ``pass`` entry the ``anthropic_api_key_pass_paths`` selector picked, so the
    key is read from the credential store rather than from ``ANTHROPIC_API_KEY`` alone.
    Constructing a bare :class:`~teatree.llm.credentials.AnthropicApiKeyCredential` here
    instead would skip the store: that credential has NO built-in ``pass`` path, so with
    the env var unset (the headless worker) every dispatch would fail although the
    configured account is readable in ``pass``. ``None`` keeps the env-only resolution for
    a caller with no routing (tests, an operator exporting the key).
    """
    model_name = native_anthropic_model_name(options)
    try:
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider
    except ImportError as exc:
        msg = (
            "The native Anthropic binding (agent_harness_provider=anthropic_api) needs the "
            "'anthropic' package — install pydantic-ai-slim[anthropic]."
        )
        raise NativeAnthropicUnavailableError(msg) from exc
    api_key = (credential or AnthropicApiKeyCredential()).resolve()
    return AnthropicModel(
        model_name,
        provider=AnthropicProvider(
            api_key=api_key, http_client=None if transport is None else httpx2.AsyncClient(transport=transport)
        ),
    )


def build_model_settings(
    model: Model,
    effort: ReasoningEffort | None,
    *,
    binding: PydanticAiBinding,
    max_tokens: int | None,
) -> ModelSettings | None:
    """The model settings for *binding*: the base ``max_tokens`` ceiling plus the reasoning effort.

    ``max_tokens`` is a base :class:`~pydantic_ai.settings.ModelSettings` key both bindings
    honour on the wire (a 4096 default truncates a long result envelope mid-JSON), so it is
    merged in unconditionally when set. The reasoning effort is the binding-specific part.

    The settings namespace is per-provider in pydantic_ai, so the effort key is
    binding-specific and NOT interchangeable: an
    :class:`~pydantic_ai.models.openai.OpenAIChatModel` reads
    ``openai_reasoning_effort`` while an
    :class:`~pydantic_ai.models.anthropic.AnthropicModel` reads ``anthropic_effort``
    and ignores every foreign key silently. Handing the OpenAI-shaped settings to the
    native Anthropic binding therefore dropped the resolved effort with no error — the
    whole effort axis was a no-op on that lane.

    The vocabularies differ too. ``HARNESS_EFFORT_SCALE[pydantic_ai]`` is the
    OpenAI/router scale (it carries ``minimal``), while the Anthropic Messages API
    accepts only ``low``/``medium``/``high``/``xhigh``/``max``. An explicitly-set
    ``anthropic_effort`` is passed STRAIGHT to the wire by pydantic_ai (no profile
    gate, no mapping), so ``minimal`` would 400. The translation therefore goes
    through pydantic_ai's own canonical
    :data:`~pydantic_ai.profiles.anthropic.ANTHROPIC_THINKING_EFFORT_MAP` via
    :func:`~pydantic_ai.profiles.anthropic.resolve_anthropic_effort`, which also owns
    the per-model ``xhigh`` passthrough decision — never a vocabulary re-invented here.

    """
    # Built as a plain mapping rather than the per-binding ``…ModelSettings`` TypedDicts: the
    # ``AnthropicModelSettings`` symbol lives in ``pydantic_ai.models.anthropic``, which imports
    # the OPTIONAL ``anthropic`` extra — naming it here (even lazily) would couple this branch to
    # an extra a router-only install does not carry, while the runtime shape is identical (a
    # TypedDict IS a dict).
    settings: dict[str, Any] = {}
    if binding is PydanticAiBinding.NATIVE_ANTHROPIC:
        settings.update(anthropic_cache_settings())
    if max_tokens is not None and max_tokens > 0:
        settings["max_tokens"] = max_tokens
    if effort is not None and reasoning_levers(model.model_name).effort:
        if binding is PydanticAiBinding.NATIVE_ANTHROPIC:
            if effort in ANTHROPIC_THINKING_EFFORT_MAP:
                settings["anthropic_effort"] = resolve_anthropic_effort(
                    effort,
                    supports_xhigh=model.profile.get("anthropic_supports_xhigh_effort", False),
                )
        else:
            settings["openai_reasoning_effort"] = effort
    return cast("ModelSettings", settings) if settings else None


def anthropic_cache_settings() -> dict[str, Any]:
    return {"cache": ANTHROPIC_CACHE_TTL, "anthropic_cache_diagnostics": True}


def build_openai_compatible_provider(
    config: OpenAICompatibleLaneConfig, run: SessionRun, *, transport: httpx2.AsyncBaseTransport | None = None
) -> OpenAIProvider:
    """Build the configured OpenAI-compatible provider for one *run*: its headers and its usage tee.

    Every provider-specific fact — the endpoint, the credential-store entry name, the extra
    headers — arrives as ordinary configuration on *config*, resolved SYNCHRONOUSLY by
    :func:`resolve_harness` (never here: this runs in the async event loop). The
    :class:`~openai.AsyncOpenAI` client carries the configured headers with the run's session id
    substituted beside ``x-lane: <lane>`` — default headers
    are the only injection point, since :class:`OpenAIProvider` sets none itself. The run's
    :class:`~teatree.llm.usage_tee.UsageTee` hooks the client's responses, which is the one place
    a router's float cost is still visible.
    """
    backend = resolve_openai_compatible_backend(
        base_url=config.base_url,
        model=config.model or "",
        credential=OpenAICompatibleCredential(pass_path_override=config.credential_entry or None),
    )
    listed = listed_headers(dict(config.extra_headers))
    headers = {name: value.replace(SESSION_PLACEHOLDER, run.session_id) for name, value in listed.items()}
    client = AsyncOpenAI(
        base_url=backend.base_url,
        api_key=backend.api_key,
        default_headers={**headers, _X_LANE_HEADER: config.lane},
        http_client=DefaultAsyncHttpxClient(event_hooks={"response": [run.usage_tee.capture]}, transport=transport),
    )
    return OpenAIProvider(openai_client=client)
