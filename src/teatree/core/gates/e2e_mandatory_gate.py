"""Mandatory-E2E FSM gate for customer-display-impacting changes.

E2E tests are mandatory for anything that could impact what is displayed to the
customer — and a backend change usually does. A customer-display-impacting change
cannot ship or be CLEARed for merge without green E2E evidence that is both
SHA-bound and POSTED — a recorded-but-unposted run does NOT satisfy the gate
— and the only
bypass requires explicit user approval, never the implementing agent's own
judgment, and counts only when the ticket's overlay accepts one
(``ReviewHooks.e2e_bypass_allowed_for``).

The gate is a pure decision over durable state — the classifier verdict, the
``E2eMandatoryRun`` evidence rows (whose ``posted_url`` proves the evidence was
posted), and the ``E2EBypassApproval`` rows — keyed on
the exact reviewed tree (``head_sha``). It mirrors the satisfiable-but-not-
suppressible shape of the on-behalf gate
(:mod:`teatree.core.on_behalf_gate_recorded`) and ``MergeClear``:

*   no display impact and no changed spec → pass; a
    diff that could not be read is presumed impacting and, if nothing below
    covers the tree, the gate DID NOT RUN rather than refusing on a classification;
*   the ticket's repo is explicitly exempt or outside the overlay's declared
    mandatory-E2E repo scope → pass without reading the diff;
*   a diff the overlay says changes runtime frontend code (``changes_runtime_frontend``) is display-impacting
    whatever an assessment says, must add or edit an e2e spec, and is never lifted by an e2e blocked outside the
    factory: only its evidence or a person's waiver for that merge request passes it;
*   a green AND posted ``E2eMandatoryRun`` serving each changed spec → pass. Named lanes require a runner receipt
    at the reviewed head. Unnamed evidence also carries across plan-only commits. A changed spec requires its
    lane's tenant and environment (:class:`~teatree.core.modelkit.e2e_lane.SpecLeg`);
*   the owner's approval of the e2e-waiver card for ``(ticket, head_sha)`` is recorded as that head's waiver;
*   an unconsumed ``E2EBypassApproval`` at ``(ticket, head_sha)``, when the
    overlay accepts a bypass → consume it single-use inside one
    ``transaction.atomic`` block, write an ``E2EBypassAudit`` row, and pass;
*   otherwise → raise :class:`E2EMandatoryGateError`, whose message names the
    remedies verbatim (the record-e2e-run command and, when the overlay accepts
    a bypass, the e2e-bypass command).

:func:`check_e2e_mandatory` is the consuming entry point (it may claim a bypass);
:func:`e2e_mandatory_verdict` maps its outcome onto the gate-verdict vocabulary
both gate sites render.
"""

import shlex
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from teatree.core.evidence.e2e_need import E2eNeed, assessed_not_visible, assessed_reason
from teatree.core.gates.e2e_repo_scope import comparable_repo_slug, repo_outside_mandatory_e2e
from teatree.core.modelkit.e2e_lane import SPEC_TARGETS, SpecLeg, counting_targets, target_flag, target_words
from teatree.core.modelkit.gate_registry import register_resolver
from teatree.core.modelkit.gate_verdict import (
    EvidenceUnavailableError,
    Pass,
    Refuse,
    Unknown,
    Verdict,
    evaluate_gate,
    guarded_read,
    read_or_refuse,
)
from teatree.core.models.e2e_bypass import E2EBypassApproval, E2EBypassAudit
from teatree.core.models.e2e_gate_inputs import GateInputs
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.ticket import Ticket
from teatree.core.overlay_loader import get_overlay

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


class E2EMandatoryGateError(InvalidTransitionError):
    """A ship / CLEAR was refused: a display-impacting change has no E2E evidence.

    A subclass of :class:`InvalidTransitionError` (sibling of
    ``DodLocalE2EError``) so a ship transition that hits it rolls back and the
    FSM stays put. The message names every satisfier the overlay accepts so
    the operator can unblock without code.
    """


def judges_frontend(overlay: "OverlayBase | None") -> bool:
    return overlay is not None and overlay.changes_runtime_frontend is not None


def shows_frontend_change(overlay: "OverlayBase | None", changed: list[str]) -> bool:
    """Whether the overlay says *changed* touches runtime frontend code; ``False`` when it judges none."""
    answer = None if overlay is None else overlay.changes_runtime_frontend
    return answer is not None and bool(answer(changed))


def bypass_is_allowed(ticket: Ticket) -> bool:
    return get_overlay(ticket.overlay or None).e2e_bypass_allowed_for(ticket)


type DiffReader = Callable[[], list[str]]


def _deleted_by_the_diff(read_deleted: DiffReader | None) -> frozenset[str]:
    """The paths the diff records as deleted; none when there is no reader or it fails, so every changed spec stays."""
    if read_deleted is None:
        return frozenset()
    read = guarded_read("the deleted files of the diff", read_deleted, neutral=[])
    return frozenset() if read.failed else frozenset(read.value)


def _required_spec_legs(overlay: "OverlayBase", ticket: Ticket, specs: tuple[str, ...]) -> tuple[SpecLeg, ...]:
    """Keep the required runs unknown until the overlay maps every surviving changed spec."""
    legs = overlay.e2e_spec_legs(ticket, specs)
    missing = set(specs).difference(leg.spec for leg in legs)
    if missing:
        msg = f"No E2E run lane mapped for {', '.join(sorted(missing))}"
        raise EvidenceUnavailableError(msg)
    return legs


def resolve_gate_inputs(
    ticket: Ticket, *, read_diff: DiffReader, head_sha: str, read_deleted: DiffReader | None = None, repo_slug: str = ""
) -> GateInputs:
    """Build :class:`GateInputs` for *ticket* at the reviewed *head_sha*.

    A changed spec the diff itself records as deleted (*read_deleted*) needs no run: nothing can run it.

    The wiring seam the ship-gate and §17.4 CLEAR call: it asks the active
    overlay to classify the diff *read_diff* returns (fail-closed default). The
    caller supplies the diff reader + head SHA so this function stays free of git
    I/O and is exhaustively testable. A diff the reader cannot produce is never
    classified as an empty one: it is presumed impacting and recorded on
    ``unread_diff``.

    An unresolved overlay raises before any evidence or waiver can stand for its requirements.

    A change the overlay's paths cannot judge (:attr:`E2eNeed.UNCERTAIN`) is display-impacting unless a confident
    NO is recorded for *head_sha*, the tree the ticket's checkouts hold and the files read; the gate never asks a model
    itself.

    A repo the overlay explicitly exempts or leaves outside a nonempty scope
    short-circuits the path classifier and reads no diff. Every other repo
    still goes through the fail-closed per-path classifier, and a resolved
    overlay says whether a user bypass counts (``e2e_bypass_allowed_for``).
    """
    overlay = get_overlay(ticket.overlay or None)
    if repo_outside_mandatory_e2e(overlay, ticket, repo_slug):
        return GateInputs(ticket=ticket, changed_files=[], head_sha=head_sha, display_impacting=False)
    bypass_allowed = overlay.e2e_bypass_allowed_for(ticket)
    diff = guarded_read("the changed-file diff", read_diff, neutral=[])
    if diff.failed:
        return GateInputs(
            ticket=ticket,
            changed_files=[],
            head_sha=head_sha,
            display_impacting=True,
            unread_diff=f"{type(diff.error).__name__}: {diff.error}",
            bypass_allowed=bypass_allowed,
            repo_slug=repo_slug,
        )
    unread_requirements = ""
    deleted_specs: frozenset[str] = frozenset()
    counting = SPEC_TARGETS
    try:
        counting = read_or_refuse("the targets of the e2e suite", counting_targets)
        specs = overlay.changed_e2e_specs(diff.value, deleted=frozenset())
        if specs:
            deleted_specs = _deleted_by_the_diff(read_deleted).intersection(specs)
        legs = _required_spec_legs(overlay, ticket, tuple(spec for spec in specs if spec not in deleted_specs))
    except EvidenceUnavailableError as exc:
        legs, unread_requirements = (), str(exc)
    need = overlay.classify_e2e_need([path for path in diff.value if path not in deleted_specs])
    frontend = shows_frontend_change(overlay, diff.value)
    assessed = (
        not frontend and need is E2eNeed.UNCERTAIN and assessed_not_visible(ticket, diff.value, head_sha=head_sha)
    )
    unassessed = need is E2eNeed.UNCERTAIN and not assessed
    return GateInputs(
        ticket=ticket,
        changed_files=diff.value,
        head_sha=head_sha,
        display_impacting=bool(unread_requirements) or frontend or need is E2eNeed.YES or unassessed,
        bypass_allowed=bypass_allowed,
        uncertain=unassessed and not frontend,
        required_legs=tuple(
            replace(leg, repo=comparable_repo_slug(repo_slug), head_sha=head_sha.strip().lower()) if leg.lane else leg
            for leg in legs
        ),
        unread_requirements=unread_requirements,
        assessed_reason=assessed_reason(ticket) if assessed else "",
        frontend=frontend,
        repo_slug=repo_slug,
        counting=counting,
    )


_DIFF_PATHS_SHOWN = 10


def _diff_summary(inputs: GateInputs) -> str:
    """The diff the verdict was computed over, so the reader never has to guess it."""
    if not inputs.changed_files:
        return "the diff enumerated no files"
    shown = inputs.changed_files[:_DIFF_PATHS_SHOWN]
    elided = len(inputs.changed_files) - len(shown)
    return ", ".join(shown) + (f" (+{elided} more)" if elided else "")


def _evidence_remedy(inputs: GateInputs) -> str:
    missing = inputs.uncovered_legs()
    if inputs.lacks_a_spec:
        specs = (
            "add or edit the e2e spec that proves the change and run it on the merge request's build "
            f"({target_words(inputs.counting)})"
        )
    elif missing:
        specs = f"run each changed e2e spec on its tenant and environment: {'; '.join(leg.label for leg in missing)}"
    else:
        specs = ""
    lead = f"{specs}\n     " if specs else ""
    at_head = f"--result green --head-sha {inputs.head_sha} --posted-url <posted_url>"
    record = f"t3 <overlay> lifecycle record-e2e-run {inputs.ticket.pk}"
    named = "".join(
        f"     Post {leg.spec}'s runner receipt with `t3 <overlay> pr post-test-plan <mr-iid> "
        f"--files <lane.evidence.json>`.\n"
        f"     Read it back with `{record} --spec {shlex.quote(leg.spec)} {at_head}` "
        f"using the returned note URL.\n"
        for leg in missing
        if leg.lane
    )
    flags = [leg.record_flags for leg in missing if not leg.lane]
    if not missing:
        flags = [f"--spec <path>{f' {target_flag(inputs.counting)}' if inputs.frontend else ''}"]
    unnamed = (
        f"write the test plan:  t3 <overlay> e2e write-test-plan --ticket {inputs.ticket.pk} "
        f"--manifest <manifest.json>\n"
        + "".join(f"     then attest it:  {record} {flag} {at_head}\n" for flag in flags)
        if flags
        else ""
    )
    waiver = (
        f"     when that cannot be done, only an admin's answer to the factory's card waives it, for this merge "
        f"request at {inputs.head_sha[:12]}\n"
        if inputs.frontend
        else ""
    )
    return f"{lead}{named}{unnamed}{waiver}"


def _assessment_hint(inputs: GateInputs) -> str:
    if not inputs.uncertain:
        return ""
    return (
        f"The changed paths left the classifier unsure, and no recorded assessment covers this tree; "
        f"t3 <overlay> ticket assess-e2e {inputs.ticket.pk} records one, and only a confident NO lifts the "
        f"requirement. "
    )


def _frontend_verdict(inputs: GateInputs) -> str:
    if not inputs.frontend:
        return ""
    if inputs.lacks_a_spec:
        return "It changes runtime frontend code and adds or edits no e2e spec that proves it. "
    return (
        "It changes runtime frontend code, so each changed spec needs a posted green run of its build on "
        f"{target_words(inputs.counting)}. "
    )


def _deny_message(inputs: GateInputs) -> str:
    from teatree.core.gates.e2e_waiver import overlay_accepts_a_waiver

    waivable = inputs.bypass_allowed or overlay_accepts_a_waiver(inputs.ticket)
    either = " EITHER" if waivable else ""
    if inputs.unread_requirements:
        verdict = (
            f"The required E2E tenant and environment of ticket {inputs.ticket.pk} at "
            f"{inputs.head_sha[:8]} could not be resolved ({inputs.unread_requirements}). "
            f"No recorded run can satisfy an unresolved requirement. Resolve the ticket customer "
            f"through the E2E run or recording command, then retry with{either}:\n"
        )
    elif inputs.unread_diff:
        verdict = (
            f"the changed files of ticket {inputs.ticket.pk} at the reviewed tree {inputs.head_sha[:8]} could not "
            f"be read ({inputs.unread_diff}), so whether the change can reach a customer display is unknown, and "
            f"no green PUBLISHED E2E evidence covers that tree. Repair the worktree so its diff reads and retry, "
            f"or satisfy the gate with{either}:\n"
        )
    elif not inputs.display_impacting:
        verdict = (
            f"Refusing to ship/CLEAR ticket {inputs.ticket.pk}: its changed E2E specs need green PUBLISHED evidence "
            f"at the reviewed tree {inputs.head_sha[:8]}. The diff at that tree: {_diff_summary(inputs)}. "
            f"Satisfy the gate with{either}:\n"
        )
    else:
        verdict = (
            f"Refusing to ship/CLEAR ticket {inputs.ticket.pk}: the change classified customer-display-"
            f"impacting and has no green PUBLISHED E2E evidence at the reviewed tree {inputs.head_sha[:8]}. "
            f"The verdict is FAIL-CLOSED and says only that a changed path did not match the overlay's "
            f"non-impacting allowlist — NOT that a serializer / view / frontend / template "
            f"file is present, since an unanticipated path reads identically. "
            f"{_assessment_hint(inputs)}{_frontend_verdict(inputs)}"
            f"The diff at that tree: {_diff_summary(inputs)}. E2E is a mandatory FSM "
            f"step for anything that could impact what is displayed to the customer, and a run recorded only in "
            f"the teatree DB is not enough — the evidence must live where reviewers read it. Satisfy the "
            f"gate with{either}:\n"
        )
    if not waivable:
        return (
            f"{verdict}     {_evidence_remedy(inputs)}"
            f"The overlay of this ticket accepts no user bypass, so E2E stays mandatory until that run is "
            f"posted and recorded."
        )
    return (
        f"{verdict}  1. {_evidence_remedy(inputs)}"
        f"  2. OR ask the owner to waive it: t3 <overlay> ticket e2e-bypass {inputs.ticket.pk} "
        f"--head-sha {inputs.head_sha}\n"
        f"That raises an owner card; only the owner's approval of it, their reply on Slack, waives the e2e, "
        f"for this commit only. "
        f"Without either, E2E stays mandatory."
    )


def check_e2e_mandatory(
    inputs: GateInputs, *, require_diff_for_evidence: bool = False, blocked_lifts: bool = True
) -> None:
    """Refuse a display-impacting ship/CLEAR without E2E evidence or a user bypass.

    CLEAR requires a readable diff to match a published run to its required legs.
    Passes silently when the gate is satisfied. When the only satisfier is a
    recorded bypass and the overlay accepts one, it is consumed single-use
    inside one ``transaction.atomic`` block together with the audit write — so
    a concurrent second evaluation cannot reuse it. Raises
    :class:`E2EMandatoryGateError` (naming the remedies the overlay accepts)
    when nothing satisfies it; a bypass the overlay rules out is left unconsumed.
    """
    if (not require_diff_for_evidence or not inputs.unread_diff) and inputs.passes_without_bypass(
        blocked_lifts=blocked_lifts
    ):
        return
    from teatree.core.gates.e2e_waiver import take_owner_e2e_waiver

    if not (take_owner_e2e_waiver(inputs.ticket, inputs.head_sha) or inputs.bypass_allowed):
        raise E2EMandatoryGateError(_deny_message(inputs))

    from django.db import transaction

    with transaction.atomic():
        consumed = E2EBypassApproval.consume(inputs.ticket, inputs.head_sha)
        if consumed is None:
            raise E2EMandatoryGateError(_deny_message(inputs))
        E2EBypassAudit.objects.create(
            approval=consumed,
            ticket=inputs.ticket,
            head_sha=consumed.head_sha,
            approver_id=consumed.approver_id,
        )


def _unmet(inputs: GateInputs, message: str) -> Verdict:
    return Unknown(message) if inputs.unread_diff or inputs.unread_requirements else Refuse(message)


def e2e_mandatory_verdict(
    inputs: GateInputs, *, require_diff_for_evidence: bool = False, blocked_lifts: bool = True
) -> Verdict:
    """Judge *inputs*: a refusal over a diff nobody read is :class:`Unknown`, never a classified refusal."""
    try:
        check_e2e_mandatory(inputs, require_diff_for_evidence=require_diff_for_evidence, blocked_lifts=blocked_lifts)
    except E2EMandatoryGateError as exc:
        return _unmet(inputs, str(exc))
    return Pass()


def standing_e2e_verdict(inputs: GateInputs, *, blocked_lifts: bool = True) -> Verdict:
    """Read the verdict without spending a waiver. A waiver already spent at this head still stands."""
    passes = inputs.evidence_serves(blocked_lifts=blocked_lifts) or waiver_stands_at_head(inputs)
    return Pass() if passes else _unmet(inputs, _deny_message(inputs))


def waiver_stands_at_head(inputs: GateInputs) -> bool:
    return E2EBypassApproval.allowed_row_exists(inputs.ticket, inputs.head_sha, used_counts=True)


@dataclass(frozen=True, slots=True)
class GateScope:
    repo_slug: str = ""
    judge: Callable[[GateInputs], Verdict] = e2e_mandatory_verdict
    repo_host: str = ""


_DEFAULT_GATE_SCOPE = GateScope()


def evaluate_e2e_mandatory(
    ticket: Ticket,
    *,
    read_head: Callable[[], str],
    read_diff: DiffReader,
    read_deleted: DiffReader | None = None,
    scope: GateScope = _DEFAULT_GATE_SCOPE,
) -> str:
    """Run the mandatory-E2E gate at both sites; return the rendered refusal, or ``""`` when it passed.

    The ship site reads HEAD from its worktree; the §17.4 CLEAR site binds
    to its ``reviewed_sha``. Either reader failing means the gate did not run. A
    recorded bypass the overlay accepts is consumed single-use here.
    """
    result = evaluate_gate(
        "e2e_mandatory",
        collect=lambda: replace(
            resolve_gate_inputs(
                ticket, read_diff=read_diff, head_sha=read_head(), read_deleted=read_deleted, repo_slug=scope.repo_slug
            ),
            repo_host=scope.repo_host,
        ),
        judge=scope.judge,
    )
    return "" if result.passed else result.render()


register_resolver("mandatory_e2e_gate_inputs", resolve_gate_inputs)
register_resolver("mandatory_e2e_bypass_allowed", bypass_is_allowed)
