"""An owner ask evidenced by a merge request is delivered only once the merge is in (and deployed, for the factory)."""

import datetime as dt
from collections.abc import Iterable

from django.db import transaction
from django.utils import timezone

from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import (
    COORDINATOR_WATCH_REQUESTER,
    FAILED_TASK_DUTY_PREFIX,
    Actor,
    AskOrigin,
    AskState,
    RefKind,
    forward_steps,
)
from teatree.owner_asks.conditions import Outcome, evaluate
from teatree.seam_default.repos import declared_repos
from teatree.url_classify import repo_and_iid


def refusal(ask: OwnerAsk, *, to_state: str, kind: str, ref: str, now: dt.datetime) -> str:
    """Why *ask* cannot move to *to_state* on this evidence yet, or an empty string when it can."""
    if ask.origin != AskOrigin.OWNER or to_state != AskState.DELIVERED or kind != RefKind.FORGE_MR:
        return ""
    parsed = repo_and_iid(ref)
    factory_project = declared_repos().factory_project
    condition = (
        "merged_deployed_read_back" if factory_project and parsed and parsed[0] == factory_project else "mr_merged"
    )
    verdict = evaluate(condition, {"url": ref}, now)
    if verdict.outcome is Outcome.PASSED:
        return ""
    return f"ask:{ask.pk} is not delivered by {ref} yet: {condition} read '{verdict.observed}'"


def deliver(ask: OwnerAsk, read_backs: Iterable[Evidence], *, actor: str) -> Evidence | None:
    """Walk *ask* to delivered on the first read-back the delivery check accepts; None, and unmoved, if none does."""
    for proof in read_backs:
        if refusal(ask, to_state=AskState.DELIVERED, kind=proof.ref_kind, ref=proof.ref, now=timezone.now()):
            continue
        try:
            with transaction.atomic():
                for step in forward_steps(ask.state, AskState.DELIVERED):
                    ask.advance(step, proof, actor=actor)
        except OwnerAskError:
            ask.refresh_from_db(fields=["state"])
            raise
        return proof
    return None


@transaction.atomic
def close_on_read_back(ask: OwnerAsk, evidence: Evidence) -> None:
    deliver(ask, (evidence,), actor=Actor.LOOP)
    ask.close_as_delivered(evidence)


@transaction.atomic
def reconcile_failure_duties() -> list[int]:
    duties = OwnerAsk.objects.open().filter(
        origin=AskOrigin.DUTY, requester=COORDINATOR_WATCH_REQUESTER, origin_key__startswith=FAILED_TASK_DUTY_PREFIX
    )
    reconciled = []
    reason = "The factory's task recovery owns this work."
    for ask in duties.select_for_update():
        OwnerAskDispatch.objects.retire_workers(ask, reason=reason)
        close_on_read_back(ask, Evidence(RefKind.CONDITION, ask.origin_key, reason))
        reconciled.append(ask.pk)
    return reconciled
