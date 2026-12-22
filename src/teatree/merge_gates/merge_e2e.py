"""What a merge request still owes the e2e gate at the head it merges, read from the forge's own diff.

A request the gate holds at its live head loses only the merge train car the factory itself joined; a merge a
person armed stays armed, and the owner is told of each.
"""

from dataclasses import dataclass, replace
from functools import partial
from typing import Protocol

import httpx

from teatree.core.gates.e2e_mandatory_gate import resolve_gate_inputs
from teatree.core.merge.armed_merge import ArmedMergeUnreadableError
from teatree.core.merge.sha_bind import read_at_bound_head
from teatree.core.merge.ticket_gates import merge_e2e_refusal, merge_e2e_verdict, overlays_checking_merge_e2e
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.modelkit.gate_verdict import (
    EvidenceUnavailableError,
    GateResult,
    Pass,
    Refuse,
    Unknown,
    Verdict,
    evaluate_gate,
)
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import Ticket
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.merge_gates.merge_gates import Gate, GateRow, GateState
from teatree.merge_gates.merge_train import auto_merge_armed, leave_own_car
from teatree.types import RawAPIDict
from teatree.utils.git_remote import host_from_remote
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

_GATE = "e2e_mandatory"


class ChangedPullRequest(Protocol):
    """A merge or pull request whose diff the gate reads, on either forge."""

    @property
    def slug(self) -> str: ...

    @property
    def url(self) -> str: ...

    def detail(self) -> RawAPIDict: ...

    def changes(self) -> list[RawAPIDict]: ...


@dataclass(frozen=True, slots=True)
class E2eAtMerge:
    state: GateState
    detail: str = ""
    refusal: str = ""

    @property
    def row(self) -> GateRow:
        return GateRow(Gate.E2E, self.state, self.detail)


def _specs_in_scope(slug: str, diff: ForgeDiff) -> tuple[str, ...]:
    overlays = overlays_checking_merge_e2e(slug)
    if not overlays:
        return ()
    paths = diff.paths()
    deleted = frozenset(diff.deleted())
    specs = (spec for overlay in overlays for spec in overlay.changed_e2e_specs(paths, deleted=deleted))
    return tuple(dict.fromkeys(specs))


def _no_ticket_owns(specs: tuple[str, ...]) -> Verdict:
    if not specs:
        return Pass()
    return Refuse(
        "no ticket owns this merge request, so no recorded run stands for its changed e2e specs "
        f"({', '.join(specs)}); each needs a green published run on its lane's tenant and environment, "
        "recorded on a ticket that owns the merge request"
    )


def _outcome[E](result: GateResult[E], owed: str) -> E2eAtMerge:
    verdict = result.verdict
    if isinstance(verdict, Pass):
        return E2eAtMerge(GateState.MET)
    state = GateState.UNCHECKED if isinstance(verdict, Unknown) else GateState.MISSING
    return E2eAtMerge(state, owed or (verdict.cause if isinstance(verdict, Unknown) else ""), result.render())


def e2e_at_merge(merge_request: ChangedPullRequest, head: str, ticket: Ticket | None) -> E2eAtMerge:
    """Whether *merge_request* may merge at *head*: its changed e2e specs each have a run on their lane's tenant."""
    diff = ForgeDiff(
        lambda: read_at_bound_head(
            head, lambda: GitLabMergeRequest.open_head(merge_request.detail()), merge_request.changes
        )
    )
    return _judge_diff(merge_request, head, ticket, diff)


def _judge_diff(request: ChangedPullRequest, head: str, ticket: Ticket | None, diff: ForgeDiff) -> E2eAtMerge:
    if ticket is None:
        unowned = evaluate_gate(_GATE, collect=lambda: _specs_in_scope(request.slug, diff), judge=_no_ticket_owns)
        return _outcome(unowned, ", ".join(unowned.evidence or ()))
    owned = evaluate_gate(
        _GATE,
        collect=lambda: replace(
            resolve_gate_inputs(
                ticket, read_diff=diff.paths, head_sha=head, read_deleted=diff.deleted, repo_slug=request.slug
            ),
            repo_host=host_from_remote(request.url),
        ),
        judge=partial(merge_e2e_verdict, spend_waiver=False),
    )
    inputs = owned.evidence
    owing = "" if inputs is None else inputs.unread_diff or "; ".join(leg.label for leg in inputs.uncovered_legs())
    return _outcome(owned, owing)


def release_armed_merge(url: str) -> str:
    """Why the e2e gate holds a merge that stays armed on *url* at its live head, else ``""``.

    Only a GitLab request whose merge checks e2e is read.
    """
    ref = pr_ref_from_url(url)
    if ref is None or ref.host_kind != "gitlab":
        return ""
    ticket = resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id)
    if ticket is None and not merge_e2e_refusal(None, ref, "", None):
        return ""
    try:
        merge_request = GitLabMergeRequest.for_url(url)
        held = _release_if_held(merge_request, merge_request.detail(), ticket)
    except EvidenceUnavailableError as exc:
        raise ArmedMergeUnreadableError(str(exc)) from exc
    except (MergeRequestUnreadableError, httpx.HTTPError) as exc:
        msg = f"whether {url} is armed to merge could not be read ({type(exc).__name__}: {exc})"
        raise ArmedMergeUnreadableError(msg) from exc
    return "" if held is None or held.left_the_train else held.why


def release_held_armed_merge(merge_request: GitLabMergeRequest, detail: RawAPIDict) -> str:
    """What the scan reports of a request already read while the e2e gate holds its armed merge, else ``""``."""
    ticket = resolve_gated_ticket(slug=merge_request.slug, pr_id=merge_request.iid)
    held = _release_if_held(merge_request, detail, ticket)
    if held is None:
        return ""
    if held.left_the_train:
        return f"the factory took its own car off the merge train, the e2e gate holds it: {held.why}"
    return f"the e2e gate holds its armed merge: {held.why}"


@dataclass(frozen=True, slots=True)
class _HeldMerge:
    why: str
    left_the_train: bool


def _release_if_held(merge_request: GitLabMergeRequest, detail: RawAPIDict, ticket: Ticket | None) -> _HeldMerge | None:
    """The train car the factory knows as its own leaves the train; any other armed merge stays; the owner is told."""
    state = detail.get("state")
    if isinstance(state, str) and state in {"closed", "merged"}:
        return None
    if state != "opened":
        msg = f"whether {merge_request.url} is armed to merge could not be read (unknown merge request state)"
        raise ArmedMergeUnreadableError(msg)
    if not auto_merge_armed(merge_request, detail):
        return None
    head = GitLabMergeRequest.open_head(detail)
    held = read_at_bound_head(
        head,
        lambda: GitLabMergeRequest.open_head(merge_request.detail()),
        partial(_merge_request_refusal, merge_request, head, ticket),
    )
    if not held:
        return None
    left = leave_own_car(merge_request)
    if ticket is not None:
        ticket.schedule_e2e_held_at_merge(head, reason=held)
    done = (
        "The factory took its own car off the merge train of"
        if left
        else "The factory does not know the armed merge as its own, so it is left in place on"
    )
    notify_user(
        f"{done} {merge_request.url} at {head[:8]}; the e2e gate holds it: {held}",
        kind=NotifyKind.INFO,
        idempotency_key=f"armed-merge-{'cancelled' if left else 'left'}:{merge_request.url}@{head}",
        audience=NotifyAudience.ADMIN_ESCALATION,
    )
    return _HeldMerge(held, left)


def _merge_request_refusal(merge_request: GitLabMergeRequest, head: str, ticket: Ticket | None) -> str:
    if ticket is None:
        return merge_e2e_refusal(None, PrRef(merge_request.slug, merge_request.iid), head, None)
    return _judge_diff(merge_request, head, ticket, ForgeDiff(merge_request.changes)).refusal
