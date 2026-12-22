"""The review nag's mention: the overlay's review group, never a person.

A reminder and a resume reply fire only while nobody has reviewed, so they ask the review group the overlay names
for the channel the thread sits in. An overlay that names none holds the post instead of naming anyone.
"""

import logging

from django.core.exceptions import ImproperlyConfigured

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.overlay_loader import get_overlay

logger = logging.getLogger(__name__)
IDENTITY_LOOKUP_ERRORS = (KeyError, OSError, RuntimeError, ValueError)


def reask_group_mention(messaging: MessagingBackend, *, overlay_name: str, channel_id: str) -> str:
    """The reminder's only mention: the overlay's review group for *channel_id*, or ``""`` (the reminder is held)."""
    try:
        group_mention = get_overlay(overlay_name or None).review_group_mention
    except ImproperlyConfigured:
        return ""
    return group_mention(messaging, channel_id) if group_mention is not None else ""
