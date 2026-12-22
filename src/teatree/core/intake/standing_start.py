"""The one core entry to a standing yes: a ticket it covers, or a run of a loop it started, needs no start card."""

import logging
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.config import get_effective_settings
from teatree.core.overlay_loader import get_overlay
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.models import Ticket

logger = logging.getLogger(__name__)


def standing_start_label(overlay: str) -> str:
    return get_effective_settings(overlay or None).standing_start_label.strip()


def standing_start_assigned(overlay: str) -> bool:
    return get_effective_settings(overlay or None).standing_start_assigned


def start_on_standing_yes(
    ticket: "Ticket",
    issue: RawAPIDict | None = None,
    *,
    throttled: bool = False,
    checked: bool = False,
    dry_run: bool = False,
) -> bool:
    """Whether the ticket's overlay approved *ticket* on an admin's standing yes; *issue* spares a forge read.

    *checked*: the check before asking found nothing against it, which a standing yes on an admin's assignment waits
    for; *dry_run*: whether that standing yes would cover it once checked, approving nothing.
    """
    try:
        hook = get_overlay(ticket.overlay or None).start_on_standing_yes
    except ImproperlyConfigured:
        return False
    if hook is None:
        return False
    try:
        return bool(hook(ticket, issue, throttled=throttled, checked=checked, dry_run=dry_run))
    except Exception:
        logger.exception("the standing yes of ticket %s was not read, so its start card is asked", ticket.pk)
        return False
