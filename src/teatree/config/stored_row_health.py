"""What a stored ``ConfigSetting`` row IS, when no live setting declaration owns it.

A row survives the removal of the key it was written under, and the resolver drops such
a row in silence. Rendered bare on an operator surface it is indistinguishable from a
live control. So every surface that lists raw rows appends :func:`stored_row_note`, and
a dead key can never read as a live one.

"Not in the known-key set" is NOT the same as "dead", which is why this is a
classifier rather than a membership test. Two kinds of row live outside the set
and each needs its own answer:

*   an :data:`INTERNAL_STATE_KEYS` row has a live owner module that reads and writes
    it, deliberately kept in ``ConfigSetting`` rather than a declared setting field —
    the "clear this" remedy would destroy working state, so it is never offered;
*   everything else is an orphan, so the row is named unknown and the remedy is offered.

The negative bucket says only what the classifier can support. Membership in
:data:`ALL_KNOWN_CONFIG_SETTINGS` answers "is this a DECLARED setting", never "does
anything read it". The difference matters: ``approval_dial`` and ``default_mode`` have live
consumers, and following a "no live consumer" remedy on them would un-graduate every
approval class and reset the mode ladder.
"""

import dataclasses

from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.config.secret_settings import is_pass_key_setting


@dataclasses.dataclass(frozen=True, slots=True)
class InternalStateKey:
    """A ``ConfigSetting`` row a live module owns, rather than a declared setting.

    *owner* is a dotted module path held as a STRING: the config layer sits below
    every module that keeps state this way, so importing one would be a backwards
    edge. ``tests/teatree_config/test_stored_row_health.py`` reads the named module
    and fails if the key no longer appears in it, so the carve-out cannot rot into
    the dead config it exists to prevent; ``tests/conformance/
    test_config_key_classification.py`` walks the inverse direction, failing when a
    key ``src/`` stores lands in no bucket at all.

    The owner is the module the key BELONGS to — the one carrying its constant. A
    different module may do the writing (an operator command, an admin action), which
    is why the note names an owner rather than a writer.
    """

    key: str
    owner: str
    purpose: str


INTERNAL_STATE_KEYS: tuple[InternalStateKey, ...] = (
    InternalStateKey(
        key="derived_forge_identities",
        owner="teatree.hooks.foreign_mr_cli",
        purpose="the logins each forge host's own token authenticates as, derived at worker boot for the hooks to read",
    ),
    InternalStateKey(
        key="loop_preset_transition_stamp",
        owner="teatree.loops.preset_transitions",
        purpose="the last-applied PRESET name the owner-facing drain and Slack line compare against",
    ),
    InternalStateKey(
        key="loop_mode_transition_stamp",
        owner="teatree.loops.preset_transitions",
        purpose="the last-applied RESOLVED MODE name the timer-chain reconcile compares against",
    ),
    InternalStateKey(
        key="loop_preset_layer_stamp",
        owner="teatree.loops.preset_transitions",
        purpose="the last-applied LAYER that chose the preset, so a person's override change is told to the admins",
    ),
    InternalStateKey(
        key="approval_dial",
        owner="teatree.core.models.approval_dial",
        purpose="the per-action-class approval trust table `effective_decision` reads at ask-time",
    ),
    InternalStateKey(
        key="default_mode",
        owner="teatree.core.mode_resolution",
        purpose="the preset the mode layer resolves when no override or schedule applies",
    ),
)

_INTERNAL_STATE_BY_KEY: dict[str, InternalStateKey] = {entry.key: entry for entry in INTERNAL_STATE_KEYS}


def internal_state_key(key: str) -> InternalStateKey | None:
    """The internal-state record for *key*, or ``None`` when it is not one."""
    return _INTERNAL_STATE_BY_KEY.get(key)


def stored_row_kind(key: str) -> str:
    """What *key* is, when it is not a live setting — the empty string when it is one.

    The remedy is offered only where clearing an orphaned row is the right move.
    Naming a live internal-state row "clearable" would hand the operator
    a destructive instruction — clearing the mode stamp makes the next transition pass
    read a switch that never happened.

    The final bucket claims only undeclaredness. The classifier reads registries, so
    "no declaration owns this key" is everything it can prove; "nothing reads it" is a
    claim about the call graph it never consults.
    """
    if key in ALL_KNOWN_CONFIG_SETTINGS or is_pass_key_setting(key):
        return ""
    state = internal_state_key(key)
    if state is not None:
        return f"internal state — {state.purpose}, owned by {state.owner}"
    remedy = f"t3 <overlay> config_setting clear {key}"
    return f"unknown — not a declared setting; clear with `{remedy}`"


def stored_row_note(key: str) -> str:
    """:func:`stored_row_kind` in the brackets a raw-row listing appends it to a row in."""
    kind = stored_row_kind(key)
    return f"[{kind}]" if kind else ""


def is_operator_configuration(key: str) -> bool:
    """Whether a stored row under *key* is CONFIGURATION rather than something else.

    A live setting. The negative cases — internal state a module owns or an orphan — share one
    consequence: nothing will ever read them back as config, so an interchange format that
    carries them is offering rows its own reader has no home for.
    """
    return key in ALL_KNOWN_CONFIG_SETTINGS


__all__ = [
    "INTERNAL_STATE_KEYS",
    "InternalStateKey",
    "internal_state_key",
    "is_operator_configuration",
    "stored_row_kind",
    "stored_row_note",
]
