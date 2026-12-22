"""The intake's exclude rule, read again before a held ticket is started or asked about."""

from django.core.exceptions import ImproperlyConfigured

from teatree.core.intake.label_admission import excluded, payload_labels
from teatree.core.intake.ticket_assessment_facts import AssessmentReader
from teatree.core.models import Ticket
from teatree.core.overlay_loader import get_overlay


def excluding_label(ticket: Ticket) -> str:
    """The exclude label *ticket*'s issue carries now, as spelled there; empty when none or the issue is unread."""
    try:
        exclude = get_overlay(ticket.overlay or None).config.exclude_labels
    except ImproperlyConfigured:
        return ""
    if not exclude:
        return ""
    labels = payload_labels(AssessmentReader(ticket).issue())
    return next((label for label in sorted(labels) if excluded((label,), exclude)), "")
