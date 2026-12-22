"""A predecessor result, rendered from the DB into a private file for one dispatch."""

import contextlib
import json
import logging
import tempfile
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TypedDict

from teatree.config import get_data_dir
from teatree.core.cleanup.checkout_registry import CACHEDIR_SIGNATURE, CACHEDIR_TAG, is_tagged_cache
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.task_lineage import review_rework_lineage, ticket_ancestors
from teatree.core.overlay_loader import get_all_overlays
from teatree.utils.run_scratch import remove_tree

logger = logging.getLogger(__name__)

_HANDOFF_FILENAME = "handoff.json"
# The owner may create and enter the store but never list it, so a dispatch cannot enumerate its siblings.
_STORE_MODE = 0o300
_DELIVERY_MODE = 0o500
_HANDOFF_MODE = 0o400


class _HandoffPayload(TypedDict):
    task_id: int
    phase: str
    result_artifact_path: str
    attempt_id: int
    artifact_path: str
    result: object


@contextlib.contextmanager
def delivered_phase_handoff(
    task: Task, *, attempt_of_run: Callable[[], TaskAttempt | None] = lambda: None
) -> Generator[Path | None]:
    """Deliver the recorded predecessor result at a phase boundary or in a review fix round."""
    sandbox = None
    for overlay in get_all_overlays().values():
        if (sandbox := overlay.agent_sandbox) is not None:
            break
    with contextlib.nullcontext() if sandbox is None else sandbox.sandbox_run(task, attempt_of_run=attempt_of_run):
        payload = _handoff_payload(task)
        if payload is None:
            yield None
            return
        store = get_data_dir("handoff")
        if sandbox is not None:
            store = sandbox.handoff_store(store)
        store.chmod(_STORE_MODE)
        if not is_tagged_cache(store):
            # Unlistable on purpose, so a checkout walk must learn to skip it from the tag instead.
            (store / CACHEDIR_TAG).write_bytes(
                CACHEDIR_SIGNATURE + b"\n# teatree phase handoffs, rendered per dispatch\n"
            )
        delivery = Path(tempfile.mkdtemp(dir=store))
        try:
            handoff = delivery / _HANDOFF_FILENAME
            handoff.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            handoff.chmod(_HANDOFF_MODE)
            delivery.chmod(_DELIVERY_MODE)
            yield handoff
        finally:
            _remove(delivery)


def _remove(delivery: Path) -> None:
    try:
        remove_tree(delivery)
    except OSError:
        logger.exception("could not remove the handoff delivery %s", delivery)


def _handoff_payload(task: Task) -> _HandoffPayload | None:
    cold_review = next(filter(None, (overlay.cold_review for overlay in get_all_overlays().values())), None)

    parent = next(ticket_ancestors(task), None)
    if parent is None:
        return None
    if normalize_phase(parent.phase) == normalize_phase(task.phase):
        rework = review_rework_lineage(task)
        if rework is None:
            return None
        parent = rework.review
    attempt = parent.attempts.effective().excluding_parks().order_by("-pk").first()
    if attempt is None:
        return None
    payload = _HandoffPayload(
        task_id=parent.pk,
        phase=parent.phase,
        result_artifact_path=parent.result_artifact_path,
        attempt_id=attempt.pk,
        artifact_path=attempt.artifact_path,
        result=attempt.result,
    )
    return payload if cold_review is None else cold_review.handoff(task, payload)
