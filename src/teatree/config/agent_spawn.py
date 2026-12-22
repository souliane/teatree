"""Resolution of the ``[agent]`` spawn-model + session pins.

Each ``[agent]`` setting is read from the DB ``ConfigSetting`` store via
:mod:`teatree.config.cold_reader` (a Django-free reader of the canonical DB),
one DB key per setting. Set a value with
``t3 <overlay> config_setting set <key> <value>``::

    t3 <overlay> config_setting set agent_skill_models '{"code-review": [{"floor": "frontier"}]}'
    t3 <overlay> config_setting set agent_skill_models '{"code":[{"harness":"claude_sdk","model":"<pinned-opus-id>"}]}'
    t3 <overlay> config_setting set agent_tier_models '{"frontier": "<a-newer-sonnet-id>"}'
    t3 <overlay> config_setting set agent_pydantic_ai_tier_models '{"frontier": "vendor/some-model"}'
    t3 <overlay> config_setting set agent_tier_effort '{"balanced": "xhigh"}'

Each ``agent_skill_models`` value is a list containing either one MODEL floor
object (``floor``) or ordered route objects (``harness``, ``model``, optional
``provider``, ``tier``, and ``effort``). An empty list inherits the default. Route keys use
the identity emitted by the skill loader (bundled skills are bare manifest names,
for example ``code``); aliases are not guessed. Exactly one loaded skill may own
a route list unless the phase's primary lifecycle skill owns one: that primary
wins over routes on its companions, so a reviewing bundle containing both
``review`` and ``code`` uses ``review``. Multiple routed companions with no
primary owner fail loudly. There is deliberately no scalar ``skill_effort``
axis. A route candidate may pin ``effort`` because each model in an ordered
fallback can need a different setting. Otherwise the reasoning-effort dial is
per-ABSTRACT-TIER via ``agent_tier_effort`` (which reaches every
sub-agent spawn through
:func:`teatree.agents.model_tiering.resolve_spawn_effort`).

``agent_tier_models`` mirrors ``agent_skill_models``: each entry overrides the
concrete model id a tier resolves to, merged OVER the
:data:`teatree.agents.model_tiering.tier_models()` shipped default. It is the
config escape hatch for the "single source of truth" model constant — adopting a
new model is one DB row, with no code edit.

``agent_tier_effort`` mirrors ``agent_tier_models`` exactly: each entry
overrides the reasoning effort an abstract tier spawns with, merged OVER the
:data:`teatree.agents.model_tiering.tier_effort()` shipped default. Each value
must be a member of :data:`EFFORT_SCALE` (an off-scale value is dropped, matching
the ``agent_tier_models`` tolerance), so a malformed override never poisons the
shipped per-tier effort.

:data:`_INHERIT_SENTINELS` lives here (foundation) rather than in
:mod:`teatree.agents.model_tiering` (domain) so a model value can be normalised
to ``None`` at this boundary without ``config.agent_spawn`` importing UP into
``agents``; ``model_tiering`` re-imports the set so the two layers share one
definition of "this value means inherit the default".
"""

import contextlib
from dataclasses import dataclass, field

from teatree.config import cold_reader
from teatree.config.agent_enums import AgentHarness
from teatree.config.tier_models import pydantic_ai_tier_models_from, tier_models_from

# Model values that explicitly opt out of a floor / pin — normalised to ``None``
# (inherit the default model, emit no ``--model`` flag). Shared with
# :mod:`teatree.agents.model_tiering`, which re-imports this set.
_INHERIT_SENTINELS = frozenset({"", "default", "inherit"})

# The strict CLI effort scale, weakest to strongest. ``max`` is the ceiling
# (above ``xhigh``); there is no ``off`` — effort is always one of these five.
EFFORT_SCALE = frozenset({"low", "medium", "high", "xhigh", "max"})

# The shipped honesty-escalation target is the frontier TIER, not an alias: the tier map resolves it to an exact pinned
# id, where the bare alias ``opus`` follows the provider's newest release and the model pin refuses it.
DEFAULT_HONESTY_MODEL = "frontier"


def parse_effort(value: object) -> str | None:
    """Validate a ``session_effort`` value against :data:`EFFORT_SCALE`.

    ``None`` (absent) returns ``None``. Any present value must be a member of
    the strict CLI scale ``low | medium | high | xhigh | max`` (case- and
    whitespace-insensitive); anything else — including ``"off"`` and the empty
    string — raises :class:`ValueError`.
    """
    if value is None:
        return None
    normalised = value.strip().lower() if isinstance(value, str) else value
    if isinstance(normalised, str) and normalised in EFFORT_SCALE:
        return normalised
    valid = ", ".join(sorted(EFFORT_SCALE))
    message = f"Invalid session effort {value!r}; valid values: {valid}"
    raise ValueError(message)


def _normalize_model(value: object) -> str | None:
    """Normalise a model value: strip + map the inherit sentinels to ``None``."""
    text = str(value).strip()
    if text.lower() in _INHERIT_SENTINELS:
        return None
    return text


@dataclass(frozen=True)
class AgentRouteCandidate:
    harness: str
    model: str
    provider: str | None = None
    tier: str | None = None
    effort: str | None = None


type SkillModelPolicy = str | tuple[AgentRouteCandidate, ...] | None


class InvalidAgentConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AgentConfig:
    """The resolved ``[agent]`` spawn-model + session-pin settings.

    *   ``skill_models`` — canonical companion-skill-name → a model floor,
        an ordered harness/model route, or ``None`` for inherit.
        Route entries optionally pin a provider and expose a tier used to
        enforce scalar floors from the other loaded skills.
    *   ``tier_models`` — abstract-tier-name → concrete model id, merged OVER
        :data:`teatree.agents.model_tiering.tier_models()`. The config escape hatch
        for the single model constant: adopting a new model for a tier is one DB
        row. Empty by default → the shipped :data:`tier_models()` stands unchanged.
        Mirrors ``skill_models`` (a typed ``agent_tier_models`` dict); a
        non-dict value or a non-string entry value yields no override.
    *   ``pydantic_ai_tier_models`` — the ``tier_models`` sibling for the
        ``pydantic_ai`` (OpenAI-compatible) harness: abstract-tier-name → provider-native
        model/router-handle id, merged OVER
        :func:`teatree.config.registries.pydantic_ai_tier_models`. Distinct from
        ``tier_models`` because the two harnesses target different catalogs — the
        ``claude_sdk`` harness serves Claude dash-form ids, the ``pydantic_ai``
        harness serves the provider's own prefixed ids. Empty by default → the
        shipped router-handle default stands. Same mechanics/tolerance as
        ``tier_models``.
    *   ``tier_effort`` — abstract-tier-name → reasoning effort, merged OVER
        :data:`teatree.agents.model_tiering.tier_effort()`. The per-tier reasoning
        dial that reaches every sub-agent spawn. Empty by default → the shipped
        :data:`tier_effort()` stands unchanged. Mirrors ``tier_models`` (a typed
        ``agent_tier_effort`` dict); a non-dict value, a non-string entry,
        or a value off :data:`EFFORT_SCALE` yields no override.
    *   ``honesty_model`` — the most-honest model a situational honesty-critical
        escalation routes verification spawns to. Default
        ``"frontier"`` — the frontier tier, which resolves to the pinned Sonnet id with no operator opt-in.
        A stronger or different escalation target is a one-line config edit
        (``agent_honesty_model``). Normalised through :func:`_normalize_model`;
        an absent key or a sentinel value falls back to the frontier tier (a
        target that always routes, never the inherit sentinel).
    *   ``phase_harness`` and ``phase_models`` — the ``harness`` and ``model`` fields of
        the stored ``agent_stage_models``, keyed by canonical phase. Each overrides only
        the field it names, OVER the shipped stage choices. A harness value is an
        :class:`AgentHarness` (flip the pin) or ``None`` (an explicit unpin: the phase drops
        back to the configured ``agent_harness``); a model value is a tier, a model id or an
        inherit sentinel (no pin).
    """

    skill_models: dict[str, SkillModelPolicy] = field(default_factory=dict)
    honesty_model: str = DEFAULT_HONESTY_MODEL
    tier_models: dict[str, str] = field(default_factory=dict)
    pydantic_ai_tier_models: dict[str, str] = field(default_factory=dict)
    tier_effort: dict[str, str] = field(default_factory=dict)
    phase_harness: dict[str, AgentHarness | None] = field(default_factory=dict)
    phase_models: dict[str, str] = field(default_factory=dict)

    def route(self, skill: str) -> tuple[AgentRouteCandidate, ...]:
        """The ordered candidates *skill* routes over; a model floor or no entry routes over none."""
        policy = self.skill_models.get(skill)
        return policy if isinstance(policy, tuple) else ()


def _stage_choices_from(raw: object) -> tuple[dict[str, str], dict[str, AgentHarness | None]]:
    """Split the stored ``agent_stage_models`` into the per-phase model and harness overrides.

    A phase names only the fields it overrides, so an absent field keeps the shipped choice while an inherit sentinel
    is an explicit unpin. A malformed entry is skipped, so it never poisons the shipped choices.
    """
    if not isinstance(raw, dict):
        return {}, {}
    models: dict[str, str] = {}
    harnesses: dict[str, AgentHarness | None] = {}
    for phase, choice in raw.items():
        if not isinstance(choice, dict):
            continue
        if isinstance(model := choice.get("model"), str):
            models[str(phase)] = model
        if "harness" in choice:
            with contextlib.suppress(InvalidAgentConfigError):
                harnesses[str(phase)] = parse_phase_harness_entry(str(phase), choice["harness"])
    return models, harnesses


def parse_phase_harness_entry(phase: str, value: object) -> AgentHarness | None:
    """An explicit unpin is ``None``, so it stays distinct from a phase with no entry."""
    if not isinstance(value, str):
        message = f"agent_stage_models[{phase!r}].harness must be a string"
        raise InvalidAgentConfigError(message)
    if value.strip().lower() in _INHERIT_SENTINELS:
        return None
    try:
        return AgentHarness.parse(value)
    except ValueError as exc:
        message = f"agent_stage_models[{phase!r}].harness: {exc}, or inherit to unpin"
        raise InvalidAgentConfigError(message) from exc


def _route_candidate(skill: str, index: int, value: object) -> AgentRouteCandidate:
    if not isinstance(value, dict):
        message = f"agent_skill_models[{skill!r}][{index}] must be an object"
        raise InvalidAgentConfigError(message)
    unknown = set(value) - {"harness", "model", "provider", "tier", "effort"}
    if unknown:
        message = f"agent_skill_models[{skill!r}][{index}] has unknown keys: {', '.join(sorted(unknown))}"
        raise InvalidAgentConfigError(message)
    harness = value.get("harness")
    model = value.get("model")
    if not isinstance(harness, str) or not harness.strip():
        message = f"agent_skill_models[{skill!r}][{index}].harness must be a non-empty string"
        raise InvalidAgentConfigError(message)
    if not isinstance(model, str) or not model.strip():
        message = f"agent_skill_models[{skill!r}][{index}].model must be a non-empty string"
        raise InvalidAgentConfigError(message)
    provider = value.get("provider")
    tier = value.get("tier")
    effort = value.get("effort")
    if provider is not None and (not isinstance(provider, str) or not provider.strip()):
        message = f"agent_skill_models[{skill!r}][{index}].provider must be a non-empty string"
        raise InvalidAgentConfigError(message)
    if tier is not None and (not isinstance(tier, str) or not tier.strip()):
        message = f"agent_skill_models[{skill!r}][{index}].tier must be a non-empty string"
        raise InvalidAgentConfigError(message)
    try:
        parsed_effort = parse_effort(effort)
    except ValueError as exc:
        message = f"agent_skill_models[{skill!r}][{index}].effort is invalid: {exc}"
        raise InvalidAgentConfigError(message) from exc
    return AgentRouteCandidate(
        harness=harness.strip(),
        model=model.strip(),
        provider=provider.strip() if isinstance(provider, str) else None,
        tier=tier.strip().lower() if isinstance(tier, str) else None,
        effort=parsed_effort,
    )


def parse_skill_models(raw: object) -> dict[str, SkillModelPolicy]:
    """Normalise list-form floor policies or ordered routes.

    A non-dict top-level value yields an empty policy map.
    """
    if not isinstance(raw, dict):
        return {}
    resolved: dict[str, SkillModelPolicy] = {}
    for raw_skill, value in raw.items():
        skill = str(raw_skill)
        if not isinstance(value, list):
            msg = f"agent_skill_models[{skill!r}] must be a list"
            raise InvalidAgentConfigError(msg)
        if len(value) == 1 and isinstance(value[0], dict) and set(value[0]) == {"floor"}:
            resolved[skill] = _normalize_model(value[0]["floor"])
            continue
        candidates = tuple(_route_candidate(skill, index, candidate) for index, candidate in enumerate(value))
        resolved[skill] = candidates or None
    return resolved


def _tier_effort_from(raw: object) -> dict[str, str]:
    """Normalise the ``agent_tier_effort`` value into a tier → effort override map.

    Mirrors :func:`tier_models_from` exactly (non-dict → empty, per-entry
    tolerance), with one added gate: each value must be a member of
    :data:`EFFORT_SCALE` (case- and whitespace-insensitive). A non-string, blank,
    or off-scale value is skipped — the same fail-to-defaults tolerance — so a
    malformed override never poisons the shipped
    :data:`teatree.agents.model_tiering.tier_effort()` default.
    """
    if not isinstance(raw, dict):
        return {}
    resolved: dict[str, str] = {}
    for tier, effort in raw.items():
        if isinstance(effort, str) and effort.strip().lower() in EFFORT_SCALE:
            resolved[str(tier)] = effort.strip().lower()
    return resolved


def _honesty_model_from(raw: object) -> str:
    """Normalise the ``agent_honesty_model`` value to a non-empty model id.

    Shares :func:`_normalize_model`'s boundary (whitespace strip + sentinel
    handling). An absent key or a sentinel value (which normalises to ``None``)
    falls back to the frontier tier — the escalation target must always route
    to a real model, never the inherit sentinel.
    """
    if raw is None:
        return DEFAULT_HONESTY_MODEL
    return _normalize_model(raw) or DEFAULT_HONESTY_MODEL


def _confirmed_setting(key: str) -> object:
    read = cold_reader.read_setting_confirmed(key)
    if not read.readable:
        msg = f"settings store did not answer for {key}"
        raise InvalidAgentConfigError(msg)
    return read.value


def resolve_agent_config(*, confirmed: bool = False) -> AgentConfig:
    """Resolve the effective :class:`AgentConfig` from the DB ``ConfigSetting`` store.

    Each ``[agent]`` value is read as its own DB key via
    :mod:`teatree.config.cold_reader` (``agent_skill_models``, …). A missing key
    yields the field's default — the same fail-to-defaults posture as the
    ``phase_models`` loader. Every default is empty / no pin.
    """
    read = _confirmed_setting if confirmed else cold_reader.read_setting
    phase_models, phase_harness = _stage_choices_from(read("agent_stage_models"))
    return AgentConfig(
        skill_models=parse_skill_models(read("agent_skill_models")),
        honesty_model=_honesty_model_from(read("agent_honesty_model")),
        tier_models=tier_models_from(read("agent_tier_models")),
        pydantic_ai_tier_models=pydantic_ai_tier_models_from(read("agent_pydantic_ai_tier_models")),
        tier_effort=_tier_effort_from(read("agent_tier_effort")),
        phase_harness=phase_harness,
        phase_models=phase_models,
    )
