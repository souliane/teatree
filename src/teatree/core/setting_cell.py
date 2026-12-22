"""How one setting is EDITED — what its cell says about it, and whether it can be written.

:class:`~teatree.core.setting_control.SettingControl` already answers "what is this key" —
help text, shipped default, masking verdict, admissible options. This module answers the
other half: given one key's resolution, what does its cell SAY about it, and can it be written.
Deriving those twice is how "how is this key edited" drifts into two answers, so the grid reads
them from here.
"""

from dataclasses import dataclass
from enum import StrEnum

from django.urls import reverse

from teatree.config.provenance import ValueSource
from teatree.config.setting_registries import env_pin
from teatree.core.setting_control import SettingControl, wire

#: Both env verdicts — a value the parser took, and one it refused. Either way the var pins.
_ENV_SOURCES: frozenset[str] = frozenset({ValueSource.ENV.value, ValueSource.INVALID_ENV.value})


class DriftVerdict(StrEnum):
    """What a cell can say about its value against the shipped default — THREE states, not two.

    ``NO_DEFAULT`` is not ``AT_DEFAULT``: a key the shipped file carries no entry for has
    nothing to equal, so nothing was compared.
    """

    AT_DEFAULT = "at-default"
    DRIFTED = "drifted"
    NO_DEFAULT = "no-default"


def env_pin_refusal(key: str, source: str) -> str:
    """Why a cell holding *key* cannot be written, or ``""`` — the one rule the grid asks.

    A ``T3_*`` var supplying the value makes a stored write land in a layer nothing reads
    back, reporting success and changing nothing an operator can observe.

    A var whose value the parser REFUSES still pins the key: the resolver raises on it, so a
    stored write is no more readable than under a valid pin.
    """
    if source in _ENV_SOURCES and (pinned := env_pin(key)):
        return f"pinned by {pinned}"
    return ""


def verdict_for(control: SettingControl, *, overridden: bool, value: str) -> DriftVerdict:
    """One cell against the shipped default — compared as the operator SEES it.

    Identical text in the cell means identical value. An operator tier outranking a code
    default IS the drift a grid exists to surface; a key with no shipped entry to equal gets
    its own verdict rather than a claim about a comparison nothing performed.
    """
    if overridden:
        at_default = control.has_shipped_default and value == control.shipped_default
        return DriftVerdict.AT_DEFAULT if at_default else DriftVerdict.DRIFTED
    return DriftVerdict.AT_DEFAULT if control.has_shipped_default else DriftVerdict.NO_DEFAULT


@dataclass(frozen=True, slots=True)
class SettingCell:
    """One setting's value — the unit a grid renders and an edit posts."""

    key: str
    value: str  # ``***`` for a secret, else the effective value as display text
    selected: str  # the JSON literal of the effective value — what a SELECT matches options on
    source: str  # which tier of the resolution chain supplied it — the cell's tooltip
    verdict: DriftVerdict
    unwritable_reason: str = ""  # empty means the cell is editable; else why it cannot be
    #: Where this cell's edit POSTs, supplied by the builder rather than derived here.
    post_url: str = ""

    @property
    def drifts(self) -> bool:
        return self.verdict is DriftVerdict.DRIFTED

    @property
    def writable(self) -> bool:
        """Whether a write to this cell can actually take effect.

        Offering an editable control where it cannot invites a write into a layer nothing reads
        back — it reports success and changes nothing an operator can observe.
        """
        return not self.unwritable_reason

    @property
    def editable(self) -> str:
        """What a FREE-TEXT control shows — the JSON literal, except that unset renders empty.

        A control holds what it would POST, which is the right contract for a value the
        operator edits as JSON (a list, a table, a quoted string). It is the wrong thing to
        show for ``None``: a reader would have to know the wire encoding to read ``null`` as
        "not set". An empty box is the honest rendering of an unset value, and it is already
        the grid's own vocabulary — emptying a cell IS the restore-to-default gesture.
        :attr:`selected` keeps the literal, so a ``<select>`` still matches its ``null``
        option.
        """
        return "" if self.selected == wire(None) else self.selected


def settings_write_url(key: str) -> str:
    return reverse("dash:settings_set", args=[key])


__all__ = [
    "DriftVerdict",
    "SettingCell",
    "env_pin_refusal",
    "settings_write_url",
    "verdict_for",
]
