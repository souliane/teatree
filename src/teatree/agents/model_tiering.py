"""Per-phase headless model tiering by ABSTRACT TIER (§3).

On the DISPATCH-RESOLUTION path, every concrete Claude model id lives in ONE
place: the ``agent_tier_models`` registry declaration (the ``claude_sdk`` catalog; the
``pydantic_ai`` harness has its own :func:`pydantic_ai_tier_models`
catalog — see the harness-scoped note below). Production phase dispatch and the
eval scenarios reference an abstract TIER (``frontier`` / ``balanced`` /
``cheap``), never a concrete model id, so adopting a new model for a live spawn
is one edit to :data:`tier_models()` plus its CLI floor entry when one is known (or
one ``agent_tier_models`` DB row), with zero scenario or dispatch edits. The eval
LANE follows the same catalog rather
than keeping its own pins: its family aliases come from
:func:`teatree.agents.model_aliases.family_alias_models`, and its judge / capacity-fallback defaults
(``eval/loader.py``, ``eval/models.py``, ``eval/api_runner.py``) index
``tier_models()[DEFAULT_TIER]`` — so a bump can never leave the lane REQUESTING one
generation while the transcript REPORTS another. See the allowlist in
``tests/quality/test_no_hardcoded_model_ids.py`` for the remaining legitimate
(non-dispatch) id homes.

The three tiers map to three price points: ``frontier`` is the
full-reasoning tier (genuine design work), ``balanced`` the mid tier, ``cheap``
the mechanical tier. :func:`resolve_tier` reads :data:`tier_models()` (overridable
via ``agent_tier_models``); :data:`phase_models()` maps each FSM phase to
phase → tier → concrete model id.

The reasoning-effort dial is the parallel single-source constant
:data:`tier_effort()` (abstract tier → effort), read via
:func:`resolve_tier_effort`; :func:`resolve_spawn_effort` resolves phase → tier →
(same ``phase_models`` override mechanism). Every shipped tier carries an effort,
so a spawn on an abstract tier always pins one.

**Harness-scoped model + effort.**
:data:`tier_models()` is the ``claude_sdk`` catalog — Claude ids in DASH-form
(``claude-<family>-<version>``). The ``pydantic_ai`` harness's OpenAI-compatible
provider does NOT carry those dash-form ids (those serve provider-prefixed ids —
``anthropic/<dotted-id>``, the open-source pool, and named router handles), so its
catalog is the SEPARATE :func:`pydantic_ai_tier_models` (all tiers collapsing to
one router handle; the router's own bandit does the mundane-vs-hard tiering).
:func:`resolve_pydantic_ai_model` is the boundary that normalises a resolved
teatree-native id UP to the configured id for the OpenAI-compatible harness, while
an explicit provider-native pin passes through. The reasoning-EFFORT dial is
similarly harness-scoped: the two harnesses' supported effort vocabularies are not identical —
the ``claude-agent-sdk`` CLI's scale tops out at ``max``
(:data:`teatree.config.agent_spawn.EFFORT_SCALE`), while ``pydantic_ai``'s OpenAI-compatible
``ReasoningEffort`` tops out at ``xhigh`` (no ``max``) — so :func:`resolve_tier_effort`
/ :func:`resolve_spawn_effort` validate their resolved value against the ACTIVE
harness's :data:`HARNESS_EFFORT_SCALE` entry and drop an out-of-range value (falling
back to the shipped default) rather than ever handing a harness an effort string it
does not understand. The shipped :data:`tier_effort()` value (``xhigh`` for every tier) is
valid on both scales today, so this is a no-op for the shipped defaults; it only narrows an
operator's ``agent_tier_effort`` override.

The mapping is config-driven from the DB ``ConfigSetting`` store, read via
:mod:`teatree.config.cold_reader`. Set the per-phase → tier map and the tier
overrides with ``t3 <overlay> config_setting set``::

    t3 <overlay> config_setting set agent_stage_models '{"reviewing": {"model": "frontier"}, "testing": {"model": ""}}'
    t3 <overlay> config_setting set agent_tier_models '{"frontier": "<a-newer-sonnet-id>"}'
    t3 <overlay> config_setting set agent_tier_effort '{"balanced": "xhigh"}'

An ``agent_stage_models`` model may name a TIER (resolved through
:func:`resolve_tier`) or a concrete model id (passed through unchanged), so a
power user can still pin a specific model. A sentinel value (empty / ``default``
/ ``inherit``) returns ``None`` so no ``--model`` flag is added and the user's
configured default applies unchanged.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from teatree.config import AgentHarness, get_effective_settings
from teatree.config.agent_spawn import _INHERIT_SENTINELS, EFFORT_SCALE, AgentConfig, resolve_agent_config
from teatree.config.registries import (
    VERIFICATION_PHASES,
    phase_harness_defaults,
    phase_models,
    pydantic_ai_tier_models,
    tier_effort,
    tier_models,
)
from teatree.core.cost import FAMILY_TO_TIER, PRICE_TABLE, tier_of_model, tier_rank

# Oldest CLI known to serve each default model that has a compatibility floor.
MODEL_MINIMUM_CLI_VERSIONS: dict[str, str] = {
    "claude-opus-5-5": "2.1.280",
    "claude-sonnet-5-5": "2.1.284",
    "claude-haiku-5-5": "2.1.309",
}

# THE SINGLE SOURCE OF TRUTH for per-tier reasoning EFFORT — the parallel of
# :data:`tier_models()` for the effort axis. Abstract tier name -> CLI effort level
# (a member of :data:`teatree.config.agent_spawn.EFFORT_SCALE`). Overridable per tier
# via ``agent_tier_effort`` (merged OVER this default). The headless default effort
# is ``xhigh`` for every tier, set explicitly so no tier inherits whatever the CLI version defaults to.
# HARNESS-SCOPED effort vocabularies:
# the set of effort strings each headless harness (:mod:`teatree.agents.harness`)
# actually understands. :func:`resolve_tier_effort` / :func:`resolve_spawn_effort`
# drop a resolved value that is not a member of the ACTIVE harness's set (falling
# back to the shipped :data:`tier_effort()` default) rather than ever handing a
# harness an effort string outside its own scale.
#
# ``claude_sdk`` -> :data:`teatree.config.agent_spawn.EFFORT_SCALE` (the
# ``claude-agent-sdk`` CLI's own scale, unchanged — the config-time validator in
# ``config/agent_spawn.py`` already gates ``agent_tier_effort`` overrides against
# this same set). ``pydantic_ai`` -> the OpenAI-compatible ``ReasoningEffort`` /
# ``ThinkingLevel`` vocabulary pydantic_ai exposes (``minimal`` instead of
# ``claude_sdk``'s absent floor rung, no ``max`` ceiling rung).
# Keyed by the harness NAME (an ``AgentHarness`` member is a ``StrEnum``, so a plain
# registry-key string looks the same entry up — the open backend set threads a
# string harness name here). An overlay-registered third harness has no entry; callers
# ``.get(name, EFFORT_SCALE)`` so it falls back to the ``claude_sdk`` scale.
HARNESS_EFFORT_SCALE: dict[str, frozenset[str]] = {
    AgentHarness.CLAUDE_SDK: EFFORT_SCALE,
    AgentHarness.PYDANTIC_AI: frozenset({"minimal", "low", "medium", "high", "xhigh"}),
}

# The default tier for a phase NOT in :data:`phase_models()`, and the
# default tier for an eval scenario that declares neither ``model:`` nor ``tier:``
# nor ``phase:``. The conservative mid tier.
DEFAULT_TIER = "balanced"

#: The Haiku models that reject the ``thinking`` and ``effort`` levers (:func:`reasoning_levers`): every one
#: before Haiku 5.5, dated or not.
_LEVERLESS_HAIKU = re.compile(r"haiku-[34]\b|\b3(-5)?-haiku")


# Default phase -> abstract TIER mapping. Planning, debugging and the reviews get ``frontier``; coding and the
# routine phases get ``balanced``; the very easy steps get ``cheap``. A phase NOT in this dict resolves to
# :data:`DEFAULT_TIER`. The phases a situational honesty-critical escalation routes to the most-honest model.
# These are the *verification* phases — the sub-agent that produces a rubric PASS/FAIL or otherwise verifies
# the work. This is SITUATIONAL (gated on an active escalation row), NOT a phase floor: ``phase_models()``
# keeps each verification phase at its own tier so without an active escalation these phases resolve at that
# tier.
def resolve_phase_harness(configured: str, phase: str | None, *, config: AgentConfig | None = None) -> str:
    """The harness a *phase* dispatch actually uses — *configured*, unless the phase is pinned.

    *configured* and the return are OPEN harness registry KEYS (strings), not the
    closed :class:`AgentHarness` enum — a third overlay-registered transport is a legal
    value. Resolution, first match wins:

    1.  An ``agent_stage_models`` harness override for *phase*
        (:attr:`~teatree.config.agent_spawn.AgentConfig.phase_harness`): a named
        harness FLIPS the pin, an explicit unpin (``None``) drops the phase back
        to *configured* even when the shipped default below would pin it.
    2.  The shipped ``agent_stage_models`` harness forces ``claude_sdk`` even when the
        overlay configured ``pydantic_ai`` (so the checker stays on the trusted lane while
        the maker rides the cheap one).
    3.  Otherwise (and for an absent *phase*) *configured*, unchanged.

    A stored stage naming no harness keeps the verification pin; a full swap onto
    ``pydantic_ai`` still takes one DB row (§3a #3).
    """
    if phase is None:
        return configured
    overrides = (config or resolve_agent_config()).phase_harness
    if phase in overrides:
        pinned = overrides[phase]
        return pinned.value if pinned is not None else configured
    return phase_harness_defaults().get(phase, configured)


def known_model_vocabulary() -> frozenset[str]:
    """The bare (non-provider-prefixed) model/tier tokens the doctor accepts as valid.

    The abstract tier NAMES (``frontier`` / ``balanced`` / ``cheap``), the shipped
    concrete tier-model ids of BOTH catalogs, and the price-table family
    short-names. A provider-prefixed id (``vendor/…`` — any id
    carrying a ``/``) and an operator's OWN ``agent_tier_models`` values are
    explicit pins the caller trusts separately, so they are NOT enumerated here —
    this is only the shipped vocabulary a bare pin is checked against before the
    doctor flags it as a likely typo (:func:`teatree.cli.doctor.checks_session._check_agent_skill_models`).
    """
    tokens = {
        *tier_models(),
        *tier_models().values(),
        *pydantic_ai_tier_models().values(),
        *FAMILY_TO_TIER,
        *PRICE_TABLE,
    }
    return frozenset(token.lower() for token in tokens if token)


def resolve_tier(tier: str, *, config: AgentConfig | None = None) -> str:
    """Resolve an abstract *tier* name to its concrete model id.

    Reads :data:`tier_models()`, with each entry OVERRIDABLE via the
    ``agent_tier_models`` DB setting (merged OVER the shipped default), so a
    new model is adopted in one place — this constant or one DB row. An
    unknown *tier* (not a :data:`tier_models()` key, not overridden) is passed
    through unchanged: the caller may legitimately pass a concrete model id where
    a tier is expected, and a genuine typo surfaces downstream rather than being
    silently swallowed here.
    """
    config = config or resolve_agent_config()
    merged = {**tier_models(), **config.tier_models}
    return merged.get(tier, tier)


# Capacity-exhaustion fallback ladder: a frontier spawn degrades to the balanced model
# when its primary capacity pool is exhausted, so the run continues for a turn on a
# less-loaded pool instead of parking. A balanced or cheap spawn has no fallback.
_FALLBACK_LADDER: tuple[str, ...] = ("frontier", "balanced")


def _recognized_tier_of(model: str | None) -> str | None:
    """The abstract tier of *model* when its family is KNOWN, else ``None``.

    Unlike :func:`_abstract_tier_of` (which defaults an unrecognised id to
    :data:`DEFAULT_TIER`), this returns ``None`` for a pinned id whose family
    teatree does not carry — the fallback resolver must not guess a cross-family
    degrade for an unknown pin.
    """
    lowered = (model or "").lower()
    for family, tier in FAMILY_TO_TIER.items():
        if family in lowered:
            return tier
    return None


def resolve_fallback_model(model: str | None) -> str | None:
    """The next-cheaper catalog model the ``claude_sdk`` spawn degrades to on exhaustion.

    ``fallback_model`` (claude-agent-sdk ``types.py``) lets a spawn continue on a
    model in a LESS-exhausted capacity pool for a turn instead of parking when the
    primary 429s / overloads. The ladder is the tier catalog (:data:`tier_models()`,
    :func:`resolve_tier` honouring any ``agent_tier_models`` override) walked down
    one rung along :data:`_FALLBACK_LADDER`, which ends at the balanced tier: a
    balanced or cheap run — or a pinned id whose family teatree does not recognise —
    has NO defined fallback (``None``), and teatree never guesses a cross-family degrade.
    """
    tier = _recognized_tier_of(model)
    if tier not in _FALLBACK_LADDER[:-1]:
        return None
    fallback = resolve_tier(_FALLBACK_LADDER[_FALLBACK_LADDER.index(tier) + 1])
    return None if fallback == model else fallback


class UnconfiguredOpenAICompatibleModelError(RuntimeError):
    """The ``pydantic_ai`` lane resolved no model id from any configured source."""


def _resolve_pydantic_ai_tier(tier: str, config: AgentConfig | None = None) -> str:
    """Resolve an abstract *tier* to the configured model id for the pydantic_ai harness.

    The :func:`resolve_tier` sibling for the ``pydantic_ai`` harness: reads
    :func:`pydantic_ai_tier_models`, each entry OVERRIDABLE via
    ``agent_pydantic_ai_tier_models`` (merged OVER the shipped default). Unlike
    :func:`resolve_tier` — which passes an unknown *tier* through unchanged so a
    caller may hand it a concrete id — an unknown tier here falls back to the
    :data:`DEFAULT_TIER` entry: the ``pydantic_ai`` harness MUST resolve to an id the
    configured endpoint carries, never a bare tier name it would reject. With nothing
    configured it raises rather than fabricating an id for a third party's catalog.
    """
    config = config or resolve_agent_config()
    merged = {**pydantic_ai_tier_models(), **config.pydantic_ai_tier_models}
    resolved = merged.get(tier) or merged.get(DEFAULT_TIER)
    if not resolved:
        msg = (
            "no model id configured for the OpenAI-compatible lane. Set the "
            "`openai_compatible_model` setting (or a per-tier `agent_pydantic_ai_tier_models` "
            "entry) — teatree never guesses a third party's model name."
        )
        raise UnconfiguredOpenAICompatibleModelError(msg)
    return resolved


def resolve_pydantic_ai_model(
    model_name: str | None,
    *,
    configured_model: str | None = None,
    tier: str | None = None,
    config: AgentConfig | None = None,
) -> str:
    """Normalise a resolved model id for the ``pydantic_ai`` (OpenAI-compatible) harness.

    THE dash-form id normalisation. teatree's abstract tiers resolve (via
    :data:`tier_models()`) to Claude ids in DASH-form (``claude-opus-5``) that an
    OpenAI-compatible provider's catalog does NOT carry — those serve
    PROVIDER-PREFIXED ids (``anthropic/claude-opus-5``, ``vendor/some-model``). So a
    teatree-native id (no provider ``/`` prefix — the :data:`tier_models()` default
    form, or ``None``) is normalised UP to the configured id for its abstract tier
    (:func:`_resolve_pydantic_ai_tier`). An explicit provider-native pin (ANY
    provider-prefixed id, e.g. an operator ``phase_models`` override) passes through
    UNCHANGED.

    *configured_model* is the DB-home ``openai_compatible_model`` setting — the
    whole-lane model id, config/overlay-driven, never hardcoded. It applies ONLY to
    the normalise-UP branch (a teatree-native id / ``None``), so an explicit
    provider-native pin still wins; ``None``/empty falls back to the per-tier
    :func:`pydantic_ai_tier_models` entry.

    *tier* carries the abstract tier when the caller still knows it; two tiers
    may share one Claude id, so the id alone cannot recover the intended route.
    """
    if model_name and "/" in model_name:
        return model_name
    if configured_model:
        return configured_model
    return _resolve_pydantic_ai_tier(tier or _abstract_tier_of(model_name), config)


def _abstract_tier_of(model_name: str | None) -> str:
    """The abstract tier a teatree-native Claude id belongs to, else :data:`DEFAULT_TIER`."""
    lowered = (model_name or "").lower()
    for family, tier in FAMILY_TO_TIER.items():
        if family in lowered:
            return tier
    return DEFAULT_TIER


def resolve_tier_effort(tier: str, *, harness: AgentHarness | str | None = None) -> str | None:
    """Resolve an abstract *tier* name to its reasoning EFFORT — the effort parallel of :func:`resolve_tier`.

    Reads :data:`tier_effort()`, with each entry OVERRIDABLE via the
    ``agent_tier_effort`` DB setting (merged OVER the shipped default). Unlike
    :func:`resolve_tier` — which passes an unknown *tier* through unchanged so a
    caller may hand it a concrete model id — an unknown tier here returns ``None``:
    a tier with no effort entry (a ``phase_models`` override that named a concrete
    model id) means "pin no effort, inherit the SDK default", never "pass a bogus
    value to ``--effort``".

    HARNESS-SCOPED: the resolved value is validated against :data:`HARNESS_EFFORT_SCALE`
    for *harness* (default: the resolved ``agent_harness`` DB-home setting) and dropped
    — falling back to the merged default — when it is outside that harness's vocabulary.
    The shipped default (``xhigh``) is valid on every harness's scale, so this only
    narrows an off-harness ``agent_tier_effort`` override (e.g. a ``claude_sdk``-only
    ``"max"`` reaching a ``pydantic_ai`` spawn).
    """
    harness = harness if harness is not None else get_effective_settings().agent_harness
    # An overlay-registered third harness has no entry in the built-in
    # effort-scale map, so fall back to the ``claude_sdk`` scale rather than KeyError —
    # the resolved value is validated against it and dropped if out of vocabulary.
    allowed = HARNESS_EFFORT_SCALE.get(harness, EFFORT_SCALE)
    config = resolve_agent_config()
    merged = {**tier_effort(), **config.tier_effort}
    resolved = merged.get(tier)
    if resolved is not None and resolved not in allowed:
        # The override is off the active harness's scale — fall back to the shipped
        # default; if even THAT is somehow off-scale (not the case for any shipped
        # tier), drop to None rather than emit a bogus value.
        resolved = tier_effort().get(tier)
        if resolved is not None and resolved not in allowed:
            resolved = None
    return resolved


def _resolve_phase_tier(phase: str, config: AgentConfig) -> str | None:
    """The phase's abstract tier or explicit model pin before catalog resolution."""
    overrides = config.phase_models
    if phase in overrides:
        value = overrides[phase].strip()
        if value.lower() in _INHERIT_SENTINELS:
            return None
        return value
    return phase_models().get(phase, DEFAULT_TIER)


@dataclass(frozen=True, slots=True)
class SpawnModelSelection:
    model: str | None
    tier: str | None
    effort_tier: str | None = None


def _resolve_spawn_model_selection(
    phase: str,
    *,
    skills: Iterable[str],
    session_id: str | None = None,
    task_id: int | None = None,
    config: AgentConfig | None = None,
) -> SpawnModelSelection:
    """Resolve the spawn model and retain the winning abstract tier.

    Starts from the per-phase tier before model resolution and merges in the
    ``agent_skill_models`` MODEL floor of every loaded skill in *skills*.
    The merge is *most-capable-wins*: a floor can
    only RAISE the resulting model's capability (via
    :func:`teatree.core.cost.tier_rank`, which ranks an abstract tier, an old
    short-name, and a concrete dated id identically), never lower it, so the
    merge is order-independent. A skill with no floor entry, or one whose floor
    is an inherit sentinel (``None`` after normalisation), contributes nothing.

    After the floor merge, a SITUATIONAL honesty-critical escalation can RAISE the
    winner to ``agent_honesty_model`` (default ``"frontier"``): when *phase* is a
    :data:`VERIFICATION_PHASES` phase AND an active
    :class:`~teatree.core.models.honesty_escalation.HonestyEscalation` row exists for
    *session_id*. It is most-capable-wins (only raises, never lowers) and gated, so with
    no active escalation (or both ids ``None``) it is a no-op.

    The model is ``None`` only when the phase resolved to ``None`` (a sentinel
    ``phase_models`` override that opts the phase out of tiering) AND no skill
    floor applies — the caller then passes no ``--model`` and the user's default
    model applies. Every other phase resolves to a concrete model id (phase →
    tier → model). MODEL only: there is no per-skill effort axis — the reasoning
    effort is per-abstract-TIER, resolved separately for the same spawn by
    :func:`resolve_spawn_effort`.

    The honesty-escalation raise (below) is the LAST step of resolution — nothing
    downgrades the winner afterward, so the escalated model is exactly what the
    spawn receives.
    """
    config = config or resolve_agent_config()
    phase_tier = _resolve_phase_tier(phase, config)
    winner = phase_tier
    effort_tier = phase_tier
    for skill in skills:
        floor = config.skill_models.get(skill)
        if isinstance(floor, str) and tier_rank(floor) > tier_rank(winner):
            winner = floor
    if _is_verification_phase(phase) and _honesty_escalation_active(session_id, task_id):
        honesty_rank = tier_rank(config.honesty_model)
        winner_rank = tier_rank(winner)
        if honesty_rank > winner_rank:
            winner = config.honesty_model
        if honesty_rank >= winner_rank and config.honesty_model in tier_models():
            effort_tier = config.honesty_model
    return SpawnModelSelection(
        resolve_tier(winner, config=config) if winner is not None else None,
        winner if winner in tier_models() else FAMILY_TO_TIER.get(winner or ""),
        effort_tier,
    )


def resolve_spawn_model(
    phase: str,
    *,
    skills: Iterable[str],
    session_id: str | None = None,
    task_id: int | None = None,
) -> str | None:
    """The concrete model chosen for a spawn after phase, skill, and honesty floors."""
    return _resolve_spawn_model_selection(phase, skills=skills, session_id=session_id, task_id=task_id).model


def resolve_spawn_effort(
    phase: str,
    *,
    harness: AgentHarness | str | None = None,
    session_id: str | None = None,
    task_id: int | None = None,
    selection: SpawnModelSelection | None = None,
) -> str | None:
    """Resolve the spawn EFFORT for *phase* — phase → tier → effort, the effort parallel of :func:`resolve_spawn_model`.

    for the effort constant: the same ``agent_stage_models`` model override
    picks the abstract tier, then :func:`resolve_tier_effort` maps that tier to its
    reasoning effort. So a ``phase_models`` override to a cheaper tier lowers BOTH
    the model and the effort in lock-step, and a sentinel override (empty /
    ``default`` / ``inherit``) returns ``None`` (pin no ``--effort``).

    ``None`` is returned whenever the resolved tier has no effort entry — a phase
    pinned to a concrete model id (not a tier), or a sentinel override — so those
    spawns inherit the SDK default effort. There is
    no per-skill effort axis. An active honesty escalation to an abstract tier
    raises its effort with its model; a concrete override retains the phase effort.

    *harness* threads straight through to :func:`resolve_tier_effort`. Its default is
    the ``agent_harness`` setting run through :func:`resolve_phase_harness` — the SAME
    resolution :func:`teatree.agents.harness.resolve_harness` performs — so a
    verification phase pinned off the configured harness is validated against the
    vocabulary of the backend that actually receives the spawn.
    """
    harness = harness if harness is not None else resolve_phase_harness(get_effective_settings().agent_harness, phase)
    tier = (
        selection or _resolve_spawn_model_selection(phase, skills=(), session_id=session_id, task_id=task_id)
    ).effort_tier
    return resolve_tier_effort(tier, harness=harness) if tier is not None else None


@dataclass(frozen=True)
class ReasoningLevers:
    """Which reasoning levers a run may send its model."""

    #: An explicit ``thinking={"type": "adaptive"}`` pin.
    thinking: bool
    #: A reasoning ``effort``.
    effort: bool


def reasoning_levers(model: str | None) -> ReasoningLevers:
    """Whether *model* takes an effort and an adaptive-thinking pin: the one answer every lane asks.

    A Haiku before 5.5 (:data:`_LEVERLESS_HAIKU`) rejects both levers, so it gets neither.
    Every other named model gets both, so every reasoning run deterministically thinks:
    Opus runs without thinking when the pin is omitted, and Haiku 5.5 refuses ``xhigh``
    once thinking is disabled. ``None`` (the backend's own default model) keeps the effort
    its route carries but gets no thinking pin: the model is unknown here, so the pin
    could be one it rejects.
    """
    if model and tier_of_model(model) == "haiku" and _LEVERLESS_HAIKU.search(model.lower()):
        return ReasoningLevers(thinking=False, effort=False)
    return ReasoningLevers(thinking=bool(model), effort=True)


def _is_verification_phase(phase: str) -> bool:
    """Whether *phase* is one the honesty escalation routes (a verification phase)."""
    return phase in VERIFICATION_PHASES


def _honesty_escalation_active(session_id: str | None, task_id: int | None) -> bool:
    """Whether an active honesty escalation exists for *session_id*/*task_id* — fail-SAFE.

    A thin wrapper over
    :meth:`teatree.core.models.honesty_escalation.HonestyEscalation.is_active`,
    wrapped ``try/except → False`` (same fail-to-no-effect posture as
    :attr:`AgentConfig.phase_models`). A blank *session_id* or ANY resolution
    error (an import problem, a DB error) returns ``False`` so the escalation
    silently no-ops — a resolution error must NEVER silently escalate.
    """
    if not session_id:
        return False
    try:
        from teatree.core.models import HonestyEscalation

        return HonestyEscalation.is_active(session_id, task_id=task_id)
    except Exception:  # noqa: BLE001 — best-effort; a failure degrades to disabled
        return False
