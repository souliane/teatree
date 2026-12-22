"""Every ticket transition by name, in FSM-ladder order, with the words a person reads for it.

The one home of the transition names: the ``ticket transition`` command's allow-list and
help derive from it, and the dashboard shows each transition by its label. The ladder
steps move a ticket forward to delivery; the side moves send it back, catch it up or set
it aside.
"""

LADDER_TRANSITION_LABELS: dict[str, str] = {
    "scope": "Scope",
    "start": "Start",
    "plan": "Plan",
    "code": "Code",
    "code_direct": "Code on the recorded plan",
    "test": "Test",
    "review": "Review",
    "ship": "Ship",
    "request_review": "Request review",
    "mark_merged": "Mark merged",
    "retrospect": "Retrospect",
    "mark_delivered": "Mark delivered",
}

SIDE_TRANSITION_LABELS: dict[str, str] = {
    "rework": "Back to planning",
    "recode": "Back to coding",
    "address_self_review": "Address the self-review",
    "retest_after_new_head": "Retest after a new head",
    "withdraw_ship": "Take back a refused ship",
    "reopen": "Reopen",
    "reopen_for_followup": "Reopen for a follow-up",
    # Reviewer concludes an external review with no postable/
    # approvable action — terminal disposition for the reviewing task.
    "mark_review_no_action": "Close the review with no action",
    "mark_reviewed_externally": "Mark reviewed externally",
    # Phase-driven catch-up to SELF_REVIEWED. The FSM exposes it via
    # ``get_available_FIELD_transitions`` from every non-terminal state;
    # the CLI must mirror the FSM-table surface so a ticket
    # stranded at ``review_requested`` after a failed ship can be reconciled
    # without a code-level workaround.
    "reconcile_reviewed": "Reconcile reviewed",
    "reconcile_merged": "Reconcile merged",
    "reconcile_unmerged": "Reconcile unmerged",
    # Abandon/neutralize a mis-adopted or stray ticket: ``ignore`` drives the
    # reversible terminal IGNORED state (its body stamps ``ignored_from`` and posts
    # nothing to the forge; teardown IS enqueued, keyed on the target state,
    # and the reaper's analyze-before-wipe keeps unsynced work), and ``unignore``
    # restores the pre-abandon state. ``unignore`` is not an FSM transition:
    # restoring a *stored* previous state has no static ``target``,
    # so it guards itself instead of carrying ``@transition``.
    "ignore": "Ignore",
    "unignore": "Stop ignoring",
    # ``put_on_hold`` is an FSM transition; ``release_hold``, like ``unignore``, restores a stored state.
    "put_on_hold": "Put on hold",
    "release_hold": "Release the hold",
}

TICKET_TRANSITION_LABELS: dict[str, str] = {**LADDER_TRANSITION_LABELS, **SIDE_TRANSITION_LABELS}
