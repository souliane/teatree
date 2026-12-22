"""A composing Task that never produced a card must not retry silently forever.

``raise_card`` dispatches a short-lived ``escalation_composing`` Task per
``EscalationRequest``. Two ways that can go quiet with no owner card ever
raised: the composer's text keeps failing ``QuestionCard.problems()``
(``attempts`` climbs), or the Task itself never gets admitted/claimed at all
(``attempts`` stays 0 forever). Both are a LOUD ``t3 doctor check`` FAIL,
never a silent retry — mirroring ``checks_pending_pr.py``'s own contract for
the obligation this module replaces the card-raising half of.
"""

import importlib
from typing import TYPE_CHECKING, cast

import typer
from django.apps import apps

from teatree.core.modelkit.card_composition import ERROR_KEY, investigation_hold

if TYPE_CHECKING:
    from teatree.core.models.pending_pull_request import EscalationRequest


def check_escalation_requests() -> bool:
    """FAIL on an ``EscalationRequest`` past its retry ceiling or stuck, an owner card never worded, an alert unsent."""
    # The CLI imports this module before Django's app registry is ready, so the models and the composer
    # (which imports them) are resolved here, when the check runs.
    composer = importlib.import_module("teatree.loop.owner_card_composer")
    escalation_request = cast("type[EscalationRequest]", apps.get_model("core", "EscalationRequest"))
    overdue = list(escalation_request.objects.overdue().select_related("ticket"))
    unworded = composer.uncomposable_pending()
    for row in unworded:
        error = row.evidence.get(ERROR_KEY, "unknown")
        if error == composer.NO_CARD_REASON:
            typer.echo(
                f"FAIL  owner card {row.pk} carries no structured card, so no model can word it and the owner "
                f"never sees it; dismiss it, or record the question again with a card."
            )
            continue
        if str(error).startswith(composer.UNPOSTABLE_REASON):
            typer.echo(
                f"FAIL  owner card {row.pk} failed {composer.MAX_COMPOSE_FAILURES} attempts to word it and its "
                f"recorded wording does not pass the card checks (last: {error}), so the owner never sees it; "
                f"dismiss it, or record the question again in plain words."
            )
            continue
        typer.echo(
            f"FAIL  owner card {row.pk} failed {composer.MAX_COMPOSE_FAILURES} attempts to word it (last: {error}); "
            f"it goes out in its recorded wording on the next pass."
        )
    holds = importlib.import_module("teatree.loop.owner_card_hold")
    held = holds.held_for_check()
    for row in held:
        typer.echo(
            f"FAIL  owner card {row.pk} is held for the factory to check first "
            f"({investigation_hold(row.evidence)}); {holds.held_card_state(row)}."
        )
    for request in overdue:
        reason = (
            f"{request.attempts} composing attempts failed or were rejected (last: {request.last_error}); "
            f"it is tried again once an hour"
            if request.last_error
            else "its composing Task has sat in flight too long with no card ever recorded"
        )
        typer.echo(
            f"FAIL  EscalationRequest {request.pk} ({request.situation_kind}, ticket "
            f"{request.ticket_id}) is still owed — {reason}. "
            f"This row is dropped once the underlying obligation it asks about settles; "
            f"there is no hand command to clear it directly — resolve what it is asking about."
        )
    alerts = list(escalation_request.objects.unworded_alerts())
    for alert in alerts:
        signal = alert.private_context.get("signal", {})
        typer.echo(
            f"FAIL  the unaudited-merge alert for {signal.get('slug')}#{signal.get('pr_id')} has not reached the "
            f"owner after {alert.attempts} attempt(s) (last: {alert.last_error}); it is tried again every hour "
            f"until it is sent or the merge gets an audit record: {signal.get('url')}"
        )
    return not overdue and not unworded and not held and not alerts


__all__ = ["check_escalation_requests"]
