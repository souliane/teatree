"""Leaf constants + predicates shared across the dream member-weight ladder.

The engine (:mod:`teatree.loops.dream.engine`) ranks replay members and the merge
phase (:mod:`teatree.loops.dream.merge`) picks a survivor by the SAME kind-aware
weight ladder, and three modules (engine / merge / decay) each re-derived the
"does this text carry BINDING doctrine?" heuristic. Both were copied per module, so
a change to the ladder or the binding rule had to be mirrored in three places or
they drifted. This leaf holds the single copy of each.

Imports nothing from the ``dream`` package, only a dependency-free foundation constant,
so engine / merge / decay depend on it without any risk of an import cycle.
"""

from typing import Final

#: The member kind of a rendered Slack card conversation; its factory lines are context a rule is never learned from.
SLACK_CARD_KIND: Final = "slack_card"
#: The member kind a rendered day of a person's Slack DMs carries. Anything that is not ``"memory"``
#: is a TRANSCRIPT everywhere downstream (the weight ladder's correction floor, the
#: ``TRANSCRIPT_FLOOR`` slice, ``compliance._correction_lines``), which is exactly the
#: treatment an owner DM should get — it is fresh drift, never durable doctrine.
SLACK_DM_KIND: Final = "slack_dm"
#: Members whose user lines come only from registered people, never from a harness speaking as the user.
SLACK_KINDS: Final = frozenset({SLACK_CARD_KIND, SLACK_DM_KIND})
#: The hot index phase 5 regenerates wholesale.
INDEX_NAME: Final = "MEMORY.md"
#: The cold archive index the decay phase rebuilds from ``archive/``.
ARCHIVE_INDEX_NAME: Final = "MEMORY_ARCHIVE.md"
#: The human-owned preamble emitted verbatim atop the generated index. It shares the
#: memory dir with the memories, so it needs the same exclusion the two indexes get:
#: left in the walked set it would be cross-linked, snapshotted as a lesson, and — being
#: cited by nothing — archived by the stale tier, deleting the block it exists to hold.
PRIORITY_NAME: Final = "MEMORY_PRIORITY.md"
#: Every ``*.md`` in a memory dir that is an INDEX rather than a lesson. One answer, so
#: a phase added later cannot walk a set the others exclude.
NON_MEMORY_DOCS: Final = frozenset({INDEX_NAME, ARCHIVE_INDEX_NAME, PRIORITY_NAME})

#: Weight floors per member, highest signal first — the ladder the engine ranks
#: replay members by and the merge phase orders survivors by. Kept here so the two
#: consumers can never drift. The floors are KIND-AWARE at the call site: the engine
#: reserves the ``BINDING`` / ``feedback_`` floors for curated memory members so a
#: transcript that merely QUOTES doctrine cannot outrank the memory that owns it.
WEIGHT_BINDING: Final = 100
WEIGHT_FEEDBACK: Final = 90
WEIGHT_CORRECTION: Final = 80
WEIGHT_RETRO: Final = 70
WEIGHT_COLD_REVIEW: Final = 50
WEIGHT_DENY_STREAK: Final = 40
WEIGHT_OTHER: Final = 10


def is_binding_text(text: str) -> bool:
    """True when *text* carries BINDING / Non-Negotiable doctrine.

    The single copy of the binding heuristic the engine weight, the merge survivor /
    conflict decision, and the decay signal score all read, so the three can never
    disagree on what counts as binding. Matches either the ``binding`` marker or a
    ``Non-Negotiable`` clause (both mark load-bearing user doctrine).
    """
    lowered = text.lower()
    return "binding" in lowered or "non-negotiable" in lowered


__all__ = [
    "ARCHIVE_INDEX_NAME",
    "INDEX_NAME",
    "NON_MEMORY_DOCS",
    "PRIORITY_NAME",
    "WEIGHT_BINDING",
    "WEIGHT_COLD_REVIEW",
    "WEIGHT_CORRECTION",
    "WEIGHT_DENY_STREAK",
    "WEIGHT_FEEDBACK",
    "WEIGHT_OTHER",
    "WEIGHT_RETRO",
    "is_binding_text",
]
