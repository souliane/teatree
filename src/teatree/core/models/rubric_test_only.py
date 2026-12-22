"""The live-measurement criterion is withheld from a ticket whose pull requests touch only test files.

"The plan cites at least one measurement of the LIVE system" does not apply to a test-only
change; every other criterion stays. The rule reads the changed paths
of every pull request of the ticket: when each one sits inside a ``test/`` or ``tests/`` directory the
criterion row is dropped and recorded in ``Ticket.extra['rubric_withheld']`` with the decision as its
reason; any other path, an empty list or a diff that could not be read (``None``) brings a withheld
criterion back ungraded.
"""

from collections.abc import Sequence
from typing import Literal, cast

from django.db import transaction
from django.utils import timezone

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.models.rubric import Rubric, RubricCriterion
from teatree.core.models.rubric_phase_criteria import LIVE_MEASUREMENT, TEST_ONLY_REASON, is_test_only
from teatree.core.models.ticket import Ticket

WITHHELD_KEY = "rubric_withheld"


def rule_can_act(ticket: Ticket) -> bool:
    """Whether the ticket carries the live-measurement criterion or a withheld record, so a diff read is worth it."""
    extra = Ticket.objects.get(pk=ticket.pk).extra or {}
    records = extra.get(WITHHELD_KEY) or []
    if any(isinstance(entry, dict) and entry.get("text") == LIVE_MEASUREMENT for entry in records):
        return True
    rubric = Rubric.objects.active_for_ticket(ticket)
    return rubric is not None and rubric.criteria.filter(text=LIVE_MEASUREMENT).exists()


def apply_test_only_rule(ticket: Ticket, paths: Sequence[str] | None) -> Literal["withheld", "restored", ""]:
    """Withhold or restore the live-measurement criterion for the diff *paths*; ``""`` when nothing changed."""
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        records = [entry for entry in (locked.extra or {}).get(WITHHELD_KEY) or [] if isinstance(entry, dict)]
        recorded = next((entry for entry in records if entry.get("text") == LIVE_MEASUREMENT), None)
        rubric = Rubric.objects.active_for_ticket(locked)
        row = rubric.criteria.filter(text=LIVE_MEASUREMENT).first() if rubric is not None else None
        if paths is not None and is_test_only(paths):
            if row is None:
                return ""
            entry = {
                "text_hash": row.text_hash,
                "text": row.text,
                "ordinal": row.ordinal,
                "reason": TEST_ONLY_REASON,
                "withheld_at": timezone.now().isoformat(),
            }
            row.delete()
            kept = [record for record in records if record is not recorded]
            locked.merge_extra(set_keys={WITHHELD_KEY: [*kept, entry]})
            return "withheld"
        if recorded is None:
            return ""
        locked.merge_extra(set_keys={WITHHELD_KEY: [record for record in records if record is not recorded]})
        if rubric is not None and row is None:
            spent = set(rubric.criteria.values_list("ordinal", flat=True))
            ordinal = recorded.get("ordinal")
            if not isinstance(ordinal, int) or ordinal in spent:
                ordinal = max(spent, default=-1) + 1
            RubricCriterion.objects.create(rubric=rubric, ordinal=ordinal, text=LIVE_MEASUREMENT)
        return "restored"


def apply_on_seed(ticket: Ticket, text: str) -> None:
    """Judge a just-seeded live-measurement criterion against the diffs of the ticket's recorded pull requests."""
    if text == LIVE_MEASUREMENT:
        paths = get_resolver("ticket_pr_changed_paths")(ticket)
        apply_test_only_rule(ticket, cast("Sequence[str] | None", paths))
