"""Resolve an :class:`~teatree.eval.models.EvalSpec` to its concrete model id.

The eval harness references models by ABSTRACT TIER, never a concrete id. A
scenario declares ``tier`` or ``phase`` (or nothing); this resolves either to a
concrete model id through the single
:data:`teatree.agents.model_tiering.tier_models()` constant. An explicit ``model:``
pin (the escape hatch for a deliberate concrete-id pin, possibly ``model@effort``)
wins over both, and the matrix/benchmark lanes set ``model`` per cell — so this
resolver is a no-op when ``model`` is already set.

Precedence, highest first:

1.  ``spec.model`` (non-empty) — an explicit pin, returned unchanged (the
    ``@effort`` suffix flows through untouched for the variant parser).
2.  ``spec.tier`` — resolved through ``resolve_tier``.
3.  ``spec.phase`` — its tier via ``phase_models()`` (default-tier fallback
    for an unmapped phase), then ``resolve_tier``.
4.  ``DEFAULT_TIER`` — the conservative default, resolved through ``resolve_tier``.
"""

import dataclasses

from teatree.agents.model_tiering import DEFAULT_TIER, phase_models, resolve_pydantic_ai_model, resolve_tier
from teatree.eval.model_variant import parse_model_variant
from teatree.eval.models import EvalSpec


def resolve_eval_model(spec: EvalSpec) -> str:
    """Return the concrete model id (or ``model@effort`` pin) for *spec*.

    See the module docstring for the precedence. The result is a concrete model
    id — never an abstract tier name — so the variant parser and every
    downstream consumer (model-presence check, ledger label, report) see a real
    model id.
    """
    if spec.model.strip():
        parse_model_variant(spec.model)
        return spec.model
    return resolve_tier(resolve_spec_tier(spec) or DEFAULT_TIER)


def resolve_spec_tier(spec: EvalSpec) -> str | None:
    if spec.resolved_tier is not None:
        return spec.resolved_tier
    if spec.model.strip():
        return None
    if spec.tier.strip():
        return spec.tier.strip()
    return phase_models().get(spec.phase.strip(), DEFAULT_TIER) if spec.phase.strip() else DEFAULT_TIER


def resolve_spec_model(spec: EvalSpec) -> EvalSpec:
    """Return *spec* with its concrete resolved ``model`` — the fresh-run opener.

    Every fresh-run backend opens ``run`` by resolving the abstract tier/phase to a
    concrete model id and folding it back onto the spec (a no-op when the spec
    already carries a concrete ``model``, e.g. the matrix/``--model`` lanes set it
    upstream). The resolved id then flows into the variant parse, the
    model-presence check, the ledger label, and the report.
    """
    return dataclasses.replace(spec, model=resolve_eval_model(spec), resolved_tier=resolve_spec_tier(spec))


def resolve_pydantic_ai_spec_model(spec: EvalSpec, *, configured_model: str | None) -> str:
    """The OpenAI-compatible id for a source or folded spec."""
    pinned = parse_model_variant(resolve_eval_model(spec)).model
    return resolve_pydantic_ai_model(pinned, configured_model=configured_model, tier=resolve_spec_tier(spec))
