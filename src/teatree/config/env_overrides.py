"""The T3_* environment tier of the settings, with every exported value its parser refused."""

from dataclasses import dataclass
from typing import Any

from teatree.config.setting_registries import ENV_SETTING_OVERRIDES, env_pinned_value


@dataclass(frozen=True, slots=True)
class EnvOverrideRejection:
    """A ``T3_*`` var whose exported value the setting's own parser refuses."""

    env_var: str
    raw: str
    error: ValueError

    @property
    def message(self) -> str:
        return str(self.error)


@dataclass(frozen=True, slots=True)
class EnvOverrideRead:
    """The parsed ``T3_*`` tier, and every var the parser refused, side by side."""

    values: dict[str, Any]
    rejected: dict[str, EnvOverrideRejection]


def read_env_setting_overrides() -> EnvOverrideRead:
    """The ``T3_*`` tier WITHOUT raising — a refused value is reported, never dropped.

    The settings surfaces exist to show an operator what their config resolves to, and a
    misconfigured var is exactly what they came to see; raising there kills the one page
    that could have named the bad value. Every other caller wants the raise, so the
    refusal is CARRIED here rather than swallowed, and :func:`env_setting_overrides`
    re-raises it with its original traceback.
    """
    values: dict[str, Any] = {}
    rejected: dict[str, EnvOverrideRejection] = {}
    for env_var, (field_name, parser) in ENV_SETTING_OVERRIDES.items():
        raw = env_pinned_value(env_var)
        if raw is None:
            continue
        try:
            values[field_name] = parser(raw)
        except ValueError as exc:
            rejected[field_name] = EnvOverrideRejection(env_var, raw, exc)
    return EnvOverrideRead(values, rejected)


def env_setting_overrides() -> dict[str, Any]:
    """``T3_*`` env overrides, the highest-precedence tier (see ``ENV_SETTING_OVERRIDES``).

    Public for the same reason as :func:`read_setting_layers`: provenance names this tier.
    Fails LOUD on a value the parser refuses — resolving a misconfigured pin to anything at
    all would silently run the box on a value its operator did not choose.
    """
    read = read_env_setting_overrides()
    for rejection in read.rejected.values():
        raise rejection.error
    return read.values
