"""The CLI-allowed ticket transition names — the single source of truth.

Split out of ``ticket.py`` (the cap-bound command god-module) as pure data the
``transition`` command validates against AND derives its ``--help`` text from, so
the allow-list and the documented list can never drift. The FSM owns the actual
transitions; this list must name every one of them, plus the handful of non-FSM
state mutators the CLI also dispatches — both directions are pinned by
``tests/teatree_core/management/commands/test_transition_names.py``, which derives
the expected set from the ``Ticket.state`` field rather than restating it. The
names themselves, in ladder order, are the keys of ``TICKET_TRANSITION_LABELS``.
"""

from teatree.core.models.ticket_transition_labels import TICKET_TRANSITION_LABELS

ALLOWED_TRANSITION_NAMES: tuple[str, ...] = tuple(TICKET_TRANSITION_LABELS)
ALLOWED_TRANSITIONS = frozenset(ALLOWED_TRANSITION_NAMES)
RECORDS_WHO_AND_WHY = frozenset({"put_on_hold"})
REASON_RECORDERS = ", ".join(sorted(RECORDS_WHO_AND_WHY))

TRANSITION_HELP = (
    "Transition a ticket to a new state. Allowed transition names: " + ", ".join(ALLOWED_TRANSITION_NAMES) + "."
)
REASON_HELP = f"Why; required by {REASON_RECORDERS}, which records it with who ran the transition."
