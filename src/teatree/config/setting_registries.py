"""The per-overlay / env override registries for ``UserSettings``.

The three registries that say WHERE a setting's value may come from and HOW a
stored value is coerced — the DB-home parser registry
(``OVERLAY_OVERRIDABLE_SETTINGS``), the ``T3_*`` env overrides
(``ENV_SETTING_OVERRIDES``), and the safety-posture refusal set
(``SAFETY_POSTURE_KEYS``). Split from the sibling ``settings`` module, which
declares the dataclasses themselves; re-exported from ``teatree.config`` so every
``teatree.config.<name>`` path stays valid.
"""

import os
from collections.abc import Callable
from typing import Any, Final

from teatree.config.agent_enums import AgentHarnessProvider, parse_harness_name
from teatree.config.declaration import declared_fields
from teatree.config.setting_parsers import _parse_env_bool
from teatree.config.settings import UserSettings

OVERLAY_OVERRIDABLE_SETTINGS: dict[str, Callable[[Any], Any]] = {
    key: row.parse for key, row in declared_fields(UserSettings).items()
}


# ``T3_*`` env vars that win over both the per-overlay override and the
# global setting. Mapped to ``(UserSettings field, parser)``.
BOX_GLOBAL_SETTINGS: frozenset[str] = frozenset(
    key for key, row in declared_fields(UserSettings).items() if row.box_global
)


AGENT_HARNESS_PROVIDER_ENV: Final = "T3_AGENT_HARNESS_PROVIDER"

ENV_SETTING_OVERRIDES: dict[str, tuple[str, Callable[[str], Any]]] = {
    "T3_AGENT_HARNESS": ("agent_harness", parse_harness_name),
    AGENT_HARNESS_PROVIDER_ENV: ("agent_harness_provider", AgentHarnessProvider.parse),
    "T3_OPENAI_COMPATIBLE_BASE_URL": ("openai_compatible_base_url", str),
    "T3_OPENAI_COMPATIBLE_MODEL": ("openai_compatible_model", str),
    "T3_OPENAI_COMPATIBLE_LANE": ("openai_compatible_lane", str),
    "T3_REVIEW_SKILL": ("review_skill", str),
    # These two master gates ship ON, so each needs the same one-command
    # kill switch its sibling loop gates already had — an operator stopping a
    # default-ON loop cannot be made to write a DB row first.
    "T3_WORKER_QUIESCING": ("worker_quiescing", _parse_env_bool),
}


#: Which ``T3_*`` var carries each env-overridable setting — ``ENV_SETTING_OVERRIDES`` read
#: the other way round, for the surfaces that start from a setting name.
ENV_VAR_BY_SETTING: Final[dict[str, str]] = {
    field_name: env_var for env_var, (field_name, _parser) in ENV_SETTING_OVERRIDES.items()
}


def env_pinned_value(env_var: str) -> str | None:
    """What *env_var* pins in THIS process, or ``None`` when it pins nothing.

    An exported-but-EMPTY var pins only what its parser can represent. ``T3_FOO=`` is how a
    shell neutralises an inherited pin, and reading it as a bool resolved every
    ``T3_DREAM_*`` phase to ``False`` and stopped the memory phases running — but for a list
    the empty string IS the value, the empty allowlist. The parser answers which, so the two
    cases cannot drift apart the way a second registry of "empty means unset" keys would.

    Only the EMPTY case consults the parser: a non-empty value is handed on unexamined, so a
    typo in a nonempty override still raises where the operator can see it
    rather than falling silently through to the tier below.

    The resolver and :func:`env_pin` share this one predicate so a surface can never report
    a pin the resolver does not apply.
    """
    raw = os.environ.get(env_var)
    if raw is None or raw.strip():
        return raw
    _field, parser = ENV_SETTING_OVERRIDES.get(env_var, ("", None))
    if parser is None:
        return None
    try:
        parser(raw)
    except ValueError:
        return None
    return raw


def env_pin(key: str) -> str:
    """The ``T3_*`` var pinning *key* in THIS process, or ``""`` when none is.

    The env tier outranks every stored tier, so while such a var carries a value a DB write
    to *key* lands in a layer nothing reads back: the write reports success and changes
    nothing an operator can observe. Every surface that offers or accepts an edit asks here.
    """
    env_var = ENV_VAR_BY_SETTING.get(key, "")
    return env_var if env_var and env_pinned_value(env_var) is not None else ""


# Fields whose WRITE is itself an authorization, a widened fail-closed allowlist or where a stored credential is sent;
# the MCP write surface refuses each by effect.
SAFETY_POSTURE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "send_proxy_allowlist",
        "renovate_author_logins",
        "mcp_every_caller_is_admin",
        "self_signup_email_domain",
        "decision_model",
        "decision_model_url",
        "decision_model_name",
        "openai_compatible_base_url",
        "openai_compatible_credential_entry",
    }
)
