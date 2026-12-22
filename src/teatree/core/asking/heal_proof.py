"""What a heal check proves about pending cards, each card read on its own when the batch cannot be."""

import logging
from collections.abc import Callable, Sequence

from django.db import transaction

from teatree.core.models.deferred_question import DeferredQuestion

HealCheck = Callable[[Sequence[DeferredQuestion]], dict[int, str]]

logger = logging.getLogger(__name__)


def proved_healed(name: str, check: HealCheck, rows: Sequence[DeferredQuestion]) -> dict[int, str]:
    """What *check* proves healed in *rows*; a row it cannot read stays pending and the others are still checked."""
    try:
        with transaction.atomic():
            return check(rows)
    except Exception:
        logger.warning("heal check %s failed over %d rows; checking each alone", name, len(rows), exc_info=True)
    healed: dict[int, str] = {}
    for row in rows:
        try:
            with transaction.atomic():
                healed.update(check([row]))
        except Exception:
            logger.warning("heal check %s could not read question %s; it stays pending", name, row.pk, exc_info=True)
    return healed
