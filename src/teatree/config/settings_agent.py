"""Agent mode, harness and dispatch settings declarations."""

from dataclasses import dataclass
from typing import ClassVar

from teatree.config.agent_enums import (
    AccessRoute,
    AgentHarness,
    AgentHarnessProvider,
    DecisionModelMode,
    parse_access_route_order,
    parse_harness_name,
)
from teatree.config.declaration import Category, SettingSpec, setting
from teatree.config.setting_parsers import _parse_header_map, _parse_strict_str

DECISION_MODEL_KEY_ENTRY = "decision-model/api-key"
DECISION_MODEL_ACCOUNT_ENTRY = "decision-model/account-id"


@dataclass
class _ModeHarnessSettings:
    """Mode / autonomy + the two-layer agent-harness (runtime / transport / provider) selectors."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Agents", "Mode & harness")

    # Layer 1 of the two-layer harness config model: which in-process
    # TRANSPORT an agent run uses — the transport that opens the agent session behind the
    # ``teatree.agents.harness.Harness`` protocol. ``claude_sdk`` (default, today's
    # behaviour) is the ``claude-agent-sdk`` backend; ``pydantic_ai`` is the
    # generic OpenAI-compatible backend. The backend set is OPEN:
    # this is a registry KEY, not a closed enum — an overlay registers a third
    # transport under the ``teatree.harnesses`` entry-point group and selects it here
    # by name (an unregistered name fails LOUD at dispatch, not at config parse). The
    # built-in ``AgentHarness`` values remain the two shipped keys. Per-overlay
    # overridable; ``T3_AGENT_HARNESS`` env wins.
    agent_harness: str = setting(
        AgentHarness.CLAUDE_SDK,
        spec=SettingSpec(help="which agent CLI teatree drives (claude, ...)", parse=parse_harness_name),
    )
    # Layer 2 of the two-layer harness config model: the provider/credential an agent run
    # authenticates with, CONSTRAINED by Layer 1 (``AgentHarnessProvider.valid_for(agent_harness)``).
    # The shipped default is the standing credential order: the plans first, the API key only once
    # no login can serve. A harness that does not accept it (``pydantic_ai``) reads ``None`` — no
    # pin, as does a ``claude_sdk`` install with no subscription login. ``subscription_oauth`` is
    # plans only, ``api_key`` the metered key alone. On the ``pydantic_ai`` lane ``anthropic_api``
    # selects the native Anthropic Messages-API binding, anything else the OpenAI-compatible router.
    # Per-overlay overridable; ``T3_AGENT_HARNESS_PROVIDER`` env wins.
    agent_harness_provider: AgentHarnessProvider | None = setting(
        AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY,
        spec=SettingSpec(
            help=(
                "credential the harness authenticates with — under claude_sdk: plans "
                "only, API only, or plans first with automatic failover to the API (the default)"
            ),
            parse=AgentHarnessProvider.parse,
            storage_parse=lambda value: None if value is None else AgentHarnessProvider.parse(value),
        ),
    )
    agent_route_order: list[str] = setting(
        default_factory=lambda: [AccessRoute.SUBSCRIPTION.value, AccessRoute.API_KEY.value],
        spec=SettingSpec(
            help="access routes in the order tried: the subscription logins first, then each paid route",
            parse=parse_access_route_order,
        ),
    )
    # The generic OpenAI-compatible backend — where, which model, whose key.
    # A provider is ORDINARY CONFIGURATION here, never a code path: pointing the
    # ``pydantic_ai`` harness at a different OpenAI-compatible API is these settings,
    # not a new credential class.
    #
    # The endpoint. NO default is fabricated — a wrong hardcoded host would silently
    # route real spend elsewhere — so an empty value with no
    # ``OPENAI_COMPATIBLE_BASE_URL`` env fails loud when the lane is selected.
    # Per-overlay overridable; ``T3_OPENAI_COMPATIBLE_BASE_URL`` env wins.
    openai_compatible_base_url: str = setting(
        "",
        spec=SettingSpec(
            help="base URL of the OpenAI-compatible endpoint", parse=_parse_strict_str, category=Category.PERSONAL
        ),
    )
    # The model id requested from that endpoint. Empty (the default) falls back to the
    # ``pydantic_ai_tier_models()`` id for the dispatch's abstract tier. Overrides ONLY
    # the normalise-UP branch of ``resolve_pydantic_ai_model``, so an explicit
    # provider-native model pin still wins. Per-overlay overridable;
    # ``T3_OPENAI_COMPATIBLE_MODEL`` env wins.
    openai_compatible_model: str = setting(
        "",
        spec=SettingSpec(
            help="model name requested from the OpenAI-compatible endpoint",
            parse=_parse_strict_str,
            category=Category.PERSONAL,
        ),
    )
    # The NAME of the credential-store entry the API key is read from (e.g.
    # ``<provider>/<account>/api-key``) — an entry NAME, never a key value. The
    # ``OpenAICompatibleCredential`` has no built-in default, so this is the only store
    # source; empty (the default) means it resolves from ``OPENAI_COMPATIBLE_API_KEY``
    # alone and otherwise fails loud naming this setting. Per-overlay overridable.
    openai_compatible_credential_entry: str = setting(
        "",
        spec=SettingSpec(
            help="secret-store entry holding the OpenAI-compatible key",
            parse=_parse_strict_str,
            category=Category.SECRET,
        ),
    )
    # The ``x-lane`` header every request rides, so the endpoint's analytics — and any
    # routing rule keying on it — can tell the call-site lanes apart: ``factory``
    # (default — the headless factory dispatch), ``eval`` (the eval CI job, set via
    # ``T3_OPENAI_COMPATIBLE_LANE=eval`` in that job's env), and ``bulk`` (a secondary
    # overlay's cheap bulk legs). Resolved SYNCHRONOUSLY in ``resolve_harness``. Inert
    # until an overlay opts into ``agent_harness=pydantic_ai``. Per-overlay overridable;
    # ``T3_OPENAI_COMPATIBLE_LANE`` env wins.
    openai_compatible_lane: str = setting(
        "factory",
        spec=SettingSpec(help="which work lane routes to the OpenAI-compatible endpoint", parse=_parse_strict_str),
    )
    # Extra headers every OpenAI-compatible request carries beside ``x-lane`` (a router's
    # session-affinity and cost headers); ``{session}`` in a value becomes the run's session id.
    # Inert until an overlay opts into ``agent_harness=pydantic_ai``. Per-overlay overridable.
    openai_compatible_extra_headers: dict[str, str] = setting(
        default_factory=dict,
        spec=SettingSpec(
            help="extra headers sent to the OpenAI-compatible endpoint; {session} is the run id",
            parse=_parse_header_map,
            category=Category.PERSONAL,
        ),
    )
    decision_model_url: str = setting(
        "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/cloudflare/{model}",
        spec=SettingSpec(
            help=(
                "URL of the decision API; {model} in it becomes the model asked and {account} the account stored "
                "beside the key; empty: the LLM harness alone decides"
            ),
            parse=_parse_strict_str,
            category=Category.PERSONAL,
        ),
    )
    decision_model_name: str = setting(
        "clef-2",
        spec=SettingSpec(
            help="the decision model asked, as the decision API names it; empty: the LLM harness alone decides",
            parse=_parse_strict_str,
            category=Category.PERSONAL,
        ),
    )
    decision_model: DecisionModelMode = setting(
        DecisionModelMode.NO,
        spec=SettingSpec(
            help=(
                "no: the LLM harness decides; assess: it decides and the decision model is also asked, "
                "the pair recorded; yes: the decision model decides the owner's replies and messages it is sure of"
            ),
            parse=DecisionModelMode.parse,
        ),
    )
