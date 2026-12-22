"""Advisory for a Claude Code auto-compact percentage that has no effect.

For a model with a native 1M-token window, Claude Code v2.x applies ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` only when a
window is set explicitly, by the ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` env var or the ``autoCompactWindow`` setting in
``~/.claude/settings.json``. Without one the session does not auto-compact.

Setting ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` to the model's full window (``1000000``) makes the percentage apply to that
window. A smaller value lowers the trigger to a fraction of it.
"""

import os
from dataclasses import dataclass

# The models with a native 1M window. It is NOT a whole family: a previous
# generation of the same family has 200k, so a family-substring match would fire
# on a 200k model. A new 1M-native id is a one-line addition here.
#
# The ``[1m]`` suffix selects the long-context beta on a model that is NOT
# native-1M; :func:`_is_native_1m_model` strips it rather than enumerating both
# spellings.
_NATIVE_1M_MODELS: frozenset[str] = frozenset(
    {
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-opus-5",
        "claude-opus-5-5",
        "claude-sonnet-5",
        "claude-sonnet-5-5",
        "claude-mythos-5",
        "claude-mythos-5-1",
    }
)

# The window of a native-1M model.
_NATIVE_1M_WINDOW_TOKENS = 1_000_000

# The long-context beta suffix of a model name.
_LONG_CONTEXT_SUFFIX = "[1m]"

# Upper bound of ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE``.
_PCT_OVERRIDE_MAX = 100


@dataclass(frozen=True)
class AutocompactConfig:
    """Snapshot of the auto-compact-relevant harness env knobs.

    Built deliberately from environment alone — the harness reads its
    own settings.json itself; we only need to see the knobs the user
    has set explicitly to decide whether the percentage would be ignored.
    """

    pct_override: str | None
    auto_compact_window: str | None
    disable_compact: str | None
    disable_auto_compact: str | None
    model: str | None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "AutocompactConfig":
        src = env if env is not None else os.environ
        return cls(
            pct_override=src.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"),
            auto_compact_window=src.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
            disable_compact=src.get("DISABLE_COMPACT"),
            disable_auto_compact=src.get("DISABLE_AUTO_COMPACT"),
            model=src.get("CLAUDE_CODE_MODEL") or src.get("ANTHROPIC_MODEL"),
        )


def _is_truthy(value: str | None) -> bool:
    """Whether an env var reads as on (``"1"``/``"true"``/``"yes"``/``"on"``)."""
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _is_native_1m_model(model: str | None) -> bool:
    """Whether *model* has a native 1M window, in any case and with or without the ``[1m]`` suffix."""
    if not model:
        return False
    return model.strip().lower().removesuffix(_LONG_CONTEXT_SUFFIX) in _NATIVE_1M_MODELS


def native_context_window(model: str | None) -> int | None:
    return _NATIVE_1M_WINDOW_TOKENS if _is_native_1m_model(model) else None


def has_pct_override(config: AutocompactConfig) -> bool:
    """Return True iff ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` is set to a usable number.

    A number in ``(0, 100]`` enables the override. Empty / non-numeric /
    out-of-range values fall back to the default and ARE NOT a
    user-expressed preference, so we don't surface the advisory for
    them.
    """
    raw = config.pct_override
    if raw is None or not raw.strip():
        return False
    try:
        value = float(raw)
    except ValueError:
        return False
    return 0 < value <= _PCT_OVERRIDE_MAX


def percentage_has_no_effect(config: AutocompactConfig) -> bool:
    """Whether the configured percentage has no effect, decided on the env vars alone."""
    if _is_truthy(config.disable_compact) or _is_truthy(config.disable_auto_compact):
        # The user disabled compaction: an explicit opt-out.
        return False
    if not has_pct_override(config):
        # No user-configured threshold.
        return False
    if config.auto_compact_window and config.auto_compact_window.strip():
        # An explicit window makes the percentage apply.
        return False
    return _is_native_1m_model(config.model)


def recommended_env_var() -> tuple[str, str]:
    """The env-var name and value that make ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` apply to the full window."""
    return "CLAUDE_CODE_AUTO_COMPACT_WINDOW", str(_NATIVE_1M_WINDOW_TOKENS)


def advisory_text(config: AutocompactConfig) -> str | None:
    """Return the user-facing advisory, or None when no advisory is warranted.

    Designed for callers that emit ``additionalContext`` (SessionStart
    hook) and for ``t3 doctor`` text output alike — the text is the
    same content; the caller wraps it for its surface.
    """
    if not percentage_has_no_effect(config):
        return None
    var_name, var_value = recommended_env_var()
    pct = (config.pct_override or "").strip()
    model = (config.model or "").strip()
    return (
        "AUTO-COMPACT PERCENTAGE HAS NO EFFECT: "
        f"`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={pct}` is set but the Claude "
        f"Code does not auto-compact `{model}` "
        "until `CLAUDE_CODE_AUTO_COMPACT_WINDOW` is ALSO set. "
        f'Add `"{var_name}": "{var_value}"` to the `env` block in '
        "`~/.claude/settings.json` to make the percentage override "
        f"effective (auto-compact will then fire at ~{pct}% of "
        f"{var_value} tokens)."
    )
