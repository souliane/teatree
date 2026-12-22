"""The tier-to-model-id override maps the agent settings store, normalised."""


def tier_models_from(raw: object) -> dict[str, str]:
    """Normalise the ``agent_tier_models`` value into a tier → model-id override map.

    Each entry overrides the concrete model id a tier resolves to. A non-dict
    value yields an empty map, and a non-string-or-blank entry value is skipped —
    the same tolerance as ``skill_models`` — so a malformed override never
    poisons the shipped :data:`teatree.agents.model_tiering.tier_models()` default.
    """
    if not isinstance(raw, dict):
        return {}
    resolved: dict[str, str] = {}
    for tier, model in raw.items():
        if isinstance(model, str) and model.strip():
            resolved[str(tier)] = model.strip()
    return resolved


def pydantic_ai_tier_models_from(raw: object) -> dict[str, str]:
    """Normalise the ``agent_pydantic_ai_tier_models`` value into a tier → id override map.

    The ``pydantic_ai`` sibling of :func:`tier_models_from` — identical
    tolerance (non-dict → empty, a non-string-or-blank entry skipped) so a
    malformed override never poisons the shipped
    :func:`teatree.config.registries.pydantic_ai_tier_models` default.
    """
    return tier_models_from(raw)
