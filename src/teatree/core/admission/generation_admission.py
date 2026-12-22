"""Whether THIS worker's image generation may claim — read on every check, healed by a claim or the worker poll."""

import logging
from dataclasses import dataclass

from django.apps import apps
from django.db import DatabaseError, transaction

from teatree.core.modelkit.db_retry import is_missing_table_error
from teatree.generation import WORKER_GENERATION_TABLE, current_generation, short_sha

logger = logging.getLogger(__name__)


def generation_admission_refusal() -> str:
    """Refuse a worker whose image generation is draining, retired or failed."""
    sha = current_generation()
    if not sha:
        return ""
    model = apps.get_model("core", "WorkerGeneration")
    try:
        with transaction.atomic():
            state = model.objects.claim_refusing_state(sha)
    except DatabaseError as exc:
        if not is_missing_table_error(exc, table=WORKER_GENERATION_TABLE):
            raise
        logger.warning("this worker's generation %s is unregistered; registry table is not installed", short_sha(sha))
        return ""
    return f"this worker's generation {short_sha(sha)} is {state}" if state else ""


def handover_key(candidate: str) -> str:
    return f"worker_handover:{candidate}"


def handed_over_seats(candidate: str) -> int:
    """How many tasks the predecessor had claimed when it prepared the hand-over to *candidate* (0 without one)."""
    row = apps.get_model("core", "ConfigSetting").objects.filter(scope="", key=handover_key(candidate)).first()
    tasks = row.value.get("tasks") if row is not None and isinstance(row.value, dict) else None
    return len(tasks) if isinstance(tasks, list) else 0


@dataclass(frozen=True)
class GenerationStanding:
    """Whether this worker measures for the box, and the seats a hand-over passed on to it."""

    measures: bool = True
    inherited: int = 0


def generation_standing(now: float, *, peril_at: float | None, window: float) -> GenerationStanding:
    """A registered generation that is not ACTIVE never writes the shared decision; an ACTIVE successor inherits.

    It inherits the seats its predecessor held at the hand-over, for one window after activation and only until a
    peril is measured.
    """
    sha = current_generation()
    if not sha:
        return GenerationStanding()
    model = apps.get_model("core", "WorkerGeneration")
    try:
        with transaction.atomic():
            row = model.objects.for_sha(sha).only("state", "activated_at").first()
            if row is None:
                return GenerationStanding()
            if row.state != model.State.ACTIVE:
                return GenerationStanding(measures=False)
            activated = row.activated_at.timestamp() if row.activated_at is not None else None
            if (
                activated is None
                or not 0 <= now - activated <= window
                or (peril_at is not None and peril_at >= activated)
            ):
                return GenerationStanding()
            return GenerationStanding(inherited=handed_over_seats(sha))
    except DatabaseError:
        logger.warning("generation standing unreadable; measuring without an inherited count", exc_info=True)
        return GenerationStanding()


def reopen_own_stranded_drain() -> None:
    """A claim or the worker's supervisor poll, never the read path, heals a drain stranded past its deadline."""
    if sha := current_generation():
        model = apps.get_model("core", "WorkerGeneration")
        try:
            with transaction.atomic():
                model.objects.reopen_stranded_drain(sha)
        except DatabaseError as exc:
            if not is_missing_table_error(exc, table=WORKER_GENERATION_TABLE):
                raise
