"""Whether a destination's visibility lets a leak scan be skipped.

``UNKNOWN`` visibility is folded onto ``PUBLIC``: a destination the gate cannot PROVE
non-public is scanned. Detection failure never weakens the gate. A pure leaf, importable
from the cold PreToolUse hook and from Django-side gates alike.
"""

from enum import Enum


class Visibility(Enum):
    """Three-valued affirmative-public visibility of a resolved destination.

    ``UNKNOWN`` is the fail-CLOSED case a two-valued "public?" boolean collapses
    into "not public -> skip", which let a probe error on a resolvable slug ride
    out unscanned. It is kept distinct here and folded onto ``PUBLIC``,
    never onto ``NON_PUBLIC``.
    """

    PUBLIC = "public"
    NON_PUBLIC = "non-public"
    UNKNOWN = "unknown"


def scans_on_visibility(visibility: Visibility) -> bool:
    """Everything a gate cannot PROVE non-public is scanned; only ``NON_PUBLIC`` is skip-eligible."""
    return visibility is not Visibility.NON_PUBLIC
