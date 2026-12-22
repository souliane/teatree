import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from functools import partial
from typing import ClassVar

from teatree.agents.self_review_adoption import adopt_self_review
from teatree.approvals.authorizing_verdict import authorizing_verdict_at
from teatree.approvals.colleague_approval import clearing_reviewer_at, order_stands_in, renovate_refusal
from teatree.approvals.head_review import review_at
from teatree.approvals.operator_merge_scope import OperatorRefusedError
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.colleague_actions import OWN_MR_MERGE
from teatree.core.factory.merge_backlog import OwnMergeBacklog
from teatree.core.forge_host_factory import host_serving
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.gates.merge_quality_gate import build_merge_quality_contract, covering_verdict, unmet_items
from teatree.core.merge.bound_token import BoundTokenScopeError
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.merge.train_scan import text_holder
from teatree.core.models import CriticDispatch, PullRequest, ReviewVerdict, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.ticket_review_admission import class_as_our_merge_request
from teatree.core.overlay_ownership import owns_forge_item
from teatree.core.owner_order import owner_order
from teatree.core.review.forge_actors import is_renovate_mr
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, approved_at_head, username
from teatree.forge_identity.users import ConfiguredOperators
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_payload import head_sha
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.pr_sweep_types import PrSummary
from teatree.loop.scanners.scan_deadline import current_scan_deadline
from teatree.merge_critic.critic_contract import NIT_TEXT_RULE, unchanged_since_pass_block
from teatree.merge_critic.critic_refusals import ask_or_release
from teatree.merge_critic.critic_retry import critic_is_live, parked_critic
from teatree.merge_critic.critic_rounds import apply_answers, ask_owner, exhausted
from teatree.merge_gates import merge_gate_rows as gate_rows
from teatree.merge_gates.delta_carryover import CarryResult, carry_over_deletion_only
from teatree.merge_gates.factory_mr_facts import FactoryFacts
from teatree.merge_gates.followup_signal import DeferredFollowup, approved_wait, at_head, followup_signal
from teatree.merge_gates.keystone_merge import clear_and_merge, issue_clear, merge_clear
from teatree.merge_gates.merge_e2e import e2e_at_merge
from teatree.merge_gates.merge_gate_note import noted, publish_gate_note
from teatree.merge_gates.merge_gates import MERGE_TRANSITION, Gate, GateState, MergeGates
from teatree.merge_gates.merge_rework import schedule_merge_rework
from teatree.merge_gates.merge_train import TrainStanding, left_for_changed_text, scanned_train
from teatree.merge_gates.own_mr_head import ListedJudge, OpenMergeHead, judged_at_open_head
from teatree.merge_gates.own_mr_scope import (
    OWNER_MERGE_SITE,
    bot_listed_prefixes,
    factory_prefixes,
    owner_merge_prefixes,
    owner_merge_projects,
)
from teatree.merge_gates.renovate_fix import open_bot_requests, open_renovates, renovate_round, started_review_ticket
from teatree.merge_gates.resurrected_tests import Resurrection, check_resurrected
from teatree.merge_gates.scan_budget import within_budget
from teatree.merge_gates.stray_nits import settle_stray_nits
from teatree.personal_actions import merges_as_the_owner
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)

_CRITIC_JUDGING = "the merge critic is judging this head"
#: The factory approves as the owner, so a merge request they wrote needs an approval from someone else.
_OWNER_AUTHORED = "the owner wrote it, so an approval from someone other than its author is owed"
_HELD_BECAUSE = {
    "branch_conflicts": "the branch conflicts with its target",
    "critic_failed": "the critic failed this head",
    "tests_resurrected": "the branch brought back tests the target removed",
    "train_dropped": "the merge train pipeline failed at this head",
}
#: A head that cannot land is reworked even when approved: the approval is given again after the new head's review.
_REWORKED_AFTER_APPROVAL = frozenset({"branch_conflicts", "train_dropped"})
_RESURRECTED_MEMO = "resurrected_tests_checked"


def _web_url(pr: RawAPIDict) -> str:
    return str(pr.get("web_url") or "")


@dataclass(slots=True)
class OwnMrMergeScanner:
    hosts: tuple[CodeHostBackend, ...]
    owner_identities: tuple[str, ...]
    overlay_name: str
    merge_guard: Callable[[str], MergeGuard]
    colleague_action: ClassVar[str] = OWN_MR_MERGE
    #: Read by the scan phase in place of its shared 60 s; it leaves a minute of the followup tick's 240 s for acting.
    scan_deadline_seconds: ClassVar[float] = 180.0
    name: str = field(default="factory_own_mr_merge", init=False)

    def scan(self) -> list[ScanSignal]:
        self._apply_waiver_answers()
        deadline = current_scan_deadline()
        outcomes = within_budget(self._by_author(deadline), deadline, judged_at_open_head)
        signals = [outcome for _, outcome in outcomes if isinstance(outcome, ScanSignal)]
        deferred = [(url, outcome) for url, outcome in outcomes if isinstance(outcome, DeferredFollowup)]
        ran = within_budget(deferred, deadline, partial(DeferredFollowup.attempt, log=logger))
        ran_signals = [
            at_head(approved_wait(signal, approved_green=action.approved_green), action.head, confirmed=True)
            for (_, action), (_, signal) in zip(deferred, ran, strict=True)
        ]
        OwnMergeBacklog(self.overlay_name).record_pass(
            ((signal.kind, signal.payload) for signal in (*signals, *ran_signals)),
            lambda url: GitLabMergeRequest.for_url(url).detail(),
            deadline,
        )
        return [*signals, *ran_signals]

    def _by_author(self, deadline: float | None) -> list[tuple[str, "ListedJudge"]]:
        """A personal instance merges, as the owner, what they wrote and the open bot requests, trains included."""
        if (host := self._host) is None:
            return []
        ours, personal = factory_prefixes(), merges_as_the_owner()
        scope = bot_listed_prefixes() if personal else owner_merge_prefixes()
        owners = self._listed(host, self.owner_identities, (*ours, *scope))
        listing = open_bot_requests if personal else open_renovates
        renovates = {
            _web_url(pr): head_sha(pr) for pr in listing(host, owner_merge_projects(), deadline) if _web_url(pr)
        }
        bots = {} if personal else self._listed(host, self._bots(), (*ours, *bot_listed_prefixes()))
        heads = owners | bots | renovates
        for rows in (owners, bots, renovates):
            heads.update((url, head) for url, head in rows.items() if head)
        if personal:
            owned = partial(ListedJudge, judge=self._merge_owner_mr, approval=clearing_reviewer_at, owner_merges=True)
            return [(url, owned(head)) for url, head in heads.items()]
        factory = dict.fromkeys(url for url in (*bots, *owners) if url.startswith(ours))
        product = dict.fromkeys(url for url in owners if url not in factory)
        remaining = dict.fromkeys(url for url in (*bots, *renovates) if url not in factory and url not in product)
        factory_approval = partial(approved_at_head, login=self._owner)
        return [
            *((url, ListedJudge(heads[url], self._merge_factory_mr, factory_approval)) for url in factory),
            *((url, ListedJudge(heads[url], self._merge_owner_mr, clearing_reviewer_at)) for url in product),
            *((url, ListedJudge(heads[url], self._merge_bot_product_mr, clearing_reviewer_at)) for url in remaining),
        ]

    def _apply_waiver_answers(self) -> None:
        try:
            apply_answers(self._owner)
        except Exception:
            logger.exception("own MR merge: the owner's critic-waiver answers could not be applied")

    @staticmethod
    def _listed(host: CodeHostBackend, authors: Collection[str], prefixes: tuple[str, ...]) -> dict[str, str]:
        urls: dict[str, str] = {}
        for author in authors:
            for pr in host.list_my_prs(author=author):
                url = _web_url(pr)
                if url.startswith(prefixes) and not urls.get(url) and owns_forge_item(pr):
                    urls[url] = head_sha(pr)
        return urls

    @staticmethod
    def _bots() -> tuple[str, ...]:
        return declared_identities_for_url(ours[0]) if (ours := factory_prefixes()) else ()

    @property
    def _host(self) -> CodeHostBackend | None:
        return host_serving(OWNER_MERGE_SITE, self.hosts)

    @property
    def _owner(self) -> str:
        return self.owner_identities[0] if self.owner_identities else ""

    def _merge_owner_mr(self, observed: OpenMergeHead) -> ScanSignal | DeferredFollowup | None:
        merge_request, ref, pr = observed.mr, observed.ref, observed.pr
        detail, checks = observed.detail, observed.checks
        url = pr.url
        approver = checks.observe_approval(partial(clearing_reviewer_at, merge_request, pr.head_sha))
        dropped = partial(followup_signal, "train_dropped", url)
        if train := _train_step(merge_request, detail, pr, holder=partial(text_holder, ref), dropped=dropped):
            return train
        if approver is None:
            return _approval_unreadable(pr)
        if (host := self._host) and (stray := settle_stray_nits(merge_request, host)):
            return stray
        if not approver and owner_order(url):
            return self._arm_review(url, ref, pr.head_sha)
        unmet = (
            _threads_or_ci(merge_request, checks, pr.head_sha)
            if approver
            else followup_signal("waiting", url, _approval_missing_at(merge_request, pr.head_sha, renovates=False))
        )
        if unmet:
            return unmet
        guard = self.merge_guard(url)
        return (
            clear_and_merge(pr, reviewer=approver, blast_class="logic")
            if guard.allowed
            else followup_signal("merge_guarded", url, guard.reason)
        )

    def _merge_bot_product_mr(self, observed: OpenMergeHead) -> ScanSignal | None:
        merge_request, ref, pr = observed.mr, observed.ref, observed.pr
        url = pr.url
        head = pr.head_sha
        order, renovates = order_stands_in(url, observed.detail), is_renovate_mr(observed.detail)
        if (order or renovates) and (pending := self._approve_after_review(observed, order)):
            observed.checks.observe_approval(
                lambda: approved_at_head(merge_request, head, ConfiguredOperators.resolve())
            )
            return pending
        approver = observed.checks.observe_approval(partial(clearing_reviewer_at, merge_request, head))
        if approver is None:
            return _approval_unreadable(pr)
        missing = "" if approver else _approval_missing_at(merge_request, head, renovates=renovates)
        if unmet := _unmet_before_merge(merge_request, ref, head, observed.checks, missing_approval=missing):
            return unmet
        guard = self.merge_guard(url)
        if not guard.allowed:
            return followup_signal("merge_guarded", url, guard.reason)
        from teatree.approvals.operator_identity import OperatorIdentity

        try:
            owner = ConfiguredOperators.resolve() if order or renovates else self._owner
            operator = OperatorIdentity.resolve(
                merge_request, author=username(observed.detail.get("author")), owner=owner
            )
            cleared = gate_rows.live_clear_id(ref, head) or issue_clear(pr, reviewer=approver, blast_class="logic")
            merged = (
                cleared
                if isinstance(cleared, ScanSignal)
                else merge_clear(pr, cleared, approver, "logic", merging=operator.merging(ref.slug))
            )
        except (OperatorRefusedError, BoundTokenScopeError) as refused:
            return followup_signal("operator_refused", url, str(refused))
        return operator.confirm_merger(merged, merge_request)

    def _approve_after_review(self, observed: OpenMergeHead, order: OwnerGrant | None) -> ScanSignal | None:
        """Fixes, then reviews the head cold, then posts the approval; ``None`` once it is there."""
        merge_request, ref, pr = observed.mr, observed.ref, observed.pr
        detail, checks = observed.detail, observed.checks
        url, head, owner, renovates = pr.url, pr.head_sha, ConfiguredOperators.resolve(), is_renovate_mr(detail)
        if renovates and (
            fixing := renovate_round(pr, ref, detail, merge_request, lambda: checks.failure_reason(head))
        ):
            return fixing
        reviewed = review_at(merge_request, head) is not None
        if unmet := (
            _unmet_before_merge(merge_request, ref, head, checks)
            if reviewed
            else _threads_or_ci(merge_request, checks, head)
        ):
            return unmet
        if not reviewed:
            if renovates:
                started_review_ticket(url, ref, self.overlay_name)
            return self._arm_review(url, ref, head, own=not renovates)
        if approved_at_head(merge_request, head, owner):
            return None
        from teatree.approvals.operator_identity import OperatorIdentity

        try:
            operator = OperatorIdentity.resolve(merge_request, author=username(detail.get("author")), owner=owner)
        except OperatorRefusedError as refused:
            return followup_signal("operator_refused", url, str(refused))
        refusal = operator.approve_product(ref, head, order)
        return followup_signal("approve_refused", url, refusal) if refusal else None

    def _merge_factory_mr(self, observed: OpenMergeHead) -> ScanSignal | DeferredFollowup | None:
        merge_request, ref, pr = observed.mr, observed.ref, observed.pr
        detail, checks = observed.detail, observed.checks
        checks.observe_approval(partial(approved_at_head, merge_request, pr.head_sha, self._owner))
        url = pr.url
        ticket = _owning_ticket(ref, url)
        class_as_our_merge_request(ticket)
        facts = FactoryFacts(
            merge_request=merge_request,
            url=url,
            ref=ref,
            pr=pr,
            detail=detail,
            ticket=ticket,
            review=authorizing_verdict_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=pr.head_sha),
            critic=None if ticket is None else covering_verdict(ticket, pr.head_sha),
            checks=checks,
            e2e=e2e_at_merge(merge_request, pr.head_sha, ticket),
        )
        if facts.review is None and ticket is not None and not gate_rows.branch_row(detail).is_open:
            facts = _after_carry(facts, merge_request, ticket)
        if facts.review is not None and ticket is not None and not gate_rows.branch_row(detail).is_open:
            facts = replace(facts, resurrected=_resurrection(facts))
        gates = facts.gates()
        acted = self._act_on(facts, gates)
        conclude = partial(_concluded, facts, gates)
        return acted.then(conclude) if isinstance(acted, DeferredFollowup) else conclude(acted)

    def _act_on(self, facts: "FactoryFacts", gates: MergeGates) -> ScanSignal | DeferredFollowup | None:
        url = facts.url
        dropped = partial(_deferred_fix_round, facts, "train_dropped")
        train = _train_step(facts.merge_request, facts.detail, facts.pr, holder=lambda: facts.ticket, dropped=dropped)
        blocked_approval = _approval_unreadable(facts.pr) if facts.checks.approved is None else None
        if cannot_land := train or blocked_approval or _conflict_step(facts, gates):
            return cannot_land
        if facts.review is None and gate_rows.HeadChecks.only_running(gates):
            return DeferredFollowup(partial(self._review_step, facts))
        before_review = (Gate.BRANCH, Gate.THREADS, Gate.CI)
        if blocked := gates.first_open(*(before_review if facts.review is None else (*before_review, Gate.E2E))):
            return followup_signal("waiting", url, blocked.wait_reason(facts.pr.head_sha))
        if facts.review is None:
            return DeferredFollowup(partial(self._review_step, facts))
        return _approve_and_merge(facts, facts.review, owner=self._owner, owners=self.owner_identities)

    def _review_step(self, facts: "FactoryFacts") -> ScanSignal | None:
        url, ref, head = facts.url, facts.ref, facts.pr.head_sha
        if facts.ticket is not None and adopt_self_review(facts.ticket, ref, head, pr_url=url):
            return followup_signal(
                "review_adopted", url, f"a review stored before this pass is the review at {head[:8]}"
            )
        return self._arm_review(url, ref, head)

    def _arm_review(self, url: str, ref: PrRef, head: str, *, own: bool = True) -> ScanSignal | None:
        armed = AutoReviewTaskDispatcher(own_merge_request=own).enqueue(
            slug=ref.slug, pr_id=ref.pr_id, head_sha=head, pr_url=url, overlay=self.overlay_name
        )
        if armed:
            return followup_signal("review_armed", url, f"cold review armed at {head[:8]}")
        return followup_signal("waiting", url, f"no passing cold review at {head[:8]}; no new review was queued")


def _concluded(facts: FactoryFacts, gates: MergeGates, acted: ScanSignal | None) -> ScanSignal | None:
    return noted(facts.merge_request, gates, _with_unchecked(acted, facts))


def _after_carry(facts: FactoryFacts, merge_request: GitLabMergeRequest, ticket: Ticket) -> FactoryFacts:
    ref, head = facts.ref, facts.pr.head_sha
    try:
        carry = carry_over_deletion_only(merge_request, ticket=ticket, ref=ref, head=head)
    except Exception as unreadable:
        logger.exception("own MR merge: the delta since the last review of %s could not be read", facts.url)
        return replace(facts, carry=CarryResult.refused(f"the delta could not be read: {type(unreadable).__name__}"))
    if not carry.carried:
        return replace(facts, carry=carry)
    review = authorizing_verdict_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head)
    return replace(facts, review=review, carry=carry)


def _hold_before_approval(facts: FactoryFacts) -> ScanSignal | DeferredFollowup | None:
    if facts.resurrected is not None and facts.resurrected.state is GateState.MISSING:
        lines = [
            f"remove {test}: the target deleted it and the branch brought it back" for test in facts.resurrected.tests
        ]
        return DeferredFollowup(partial(_fix_round, facts, "tests_resurrected", lines))
    if facts.ticket is not None and (facts.critic is None or unmet_items(facts.critic)):
        return DeferredFollowup(partial(_critic_step, facts, facts.ticket, facts.pr.head_sha))
    return None


def _approve_and_merge(
    facts: FactoryFacts, review: ReviewVerdict, *, owner: str, owners: Collection[str]
) -> ScanSignal | DeferredFollowup | None:
    if username(facts.detail.get("author")).casefold() in {handle.casefold() for handle in owners}:
        return followup_signal("operator_refused", facts.url, _OWNER_AUTHORED)
    if (held := _hold_before_approval(facts)) is not None:
        return held
    url, ref, pr = facts.url, facts.ref, facts.pr
    reviewer, blast_class = review.reviewer_identity, str(review.blast_class)
    from teatree.approvals.operator_identity import OperatorIdentity

    try:
        operator = OperatorIdentity.resolve(
            facts.merge_request, author=username(facts.detail.get("author")), owner=owner
        )
        cleared = gate_rows.live_clear_id(ref, pr.head_sha) or issue_clear(
            pr, reviewer=reviewer, blast_class=blast_class
        )
        if isinstance(cleared, ScanSignal):
            return cleared
        if not facts.approved and (refusal := operator.approve(ref, review, pr.head_sha)):
            return followup_signal("approve_refused", url, refusal)
        facts.checks.approved = True
        merged = merge_clear(
            pr, cleared, reviewer=reviewer, blast_class=blast_class, merging=operator.merging(ref.slug)
        )
    except (OperatorRefusedError, BoundTokenScopeError) as refused:
        return followup_signal("operator_refused", url, str(refused))
    return operator.confirm_merger(merged, facts.merge_request)


def _resurrection(facts: FactoryFacts) -> Resurrection:
    head, ticket = facts.pr.head_sha, facts.ticket
    remembered = (Ticket.objects.get(pk=ticket.pk).extra or {}).get(_RESURRECTED_MEMO) if ticket is not None else None
    if isinstance(remembered, dict) and remembered.get("head") == head:
        tests = tuple(str(test) for test in remembered.get("tests") or [])
        state = GateState.MISSING if tests else GateState.MET
        return Resurrection(
            state,
            f"{len(tests)} test(s) the target removed are back: {', '.join(tests)}"
            if tests
            else "no test the target removed is back",
            tests,
        )
    found = check_resurrected(
        facts.ref,
        target_branch=str(facts.detail.get("target_branch") or ""),
        head=head,
        token=facts.merge_request.token,
    )
    if found.state is GateState.UNCHECKED:
        logger.warning("own MR merge: tests the target removed were not checked on %s: %s", facts.url, found.detail)
    elif ticket is not None:
        ticket.merge_extra(set_keys={_RESURRECTED_MEMO: {"head": head, "tests": list(found.tests)}})
    return found


def _with_unchecked(signal: ScanSignal | None, facts: FactoryFacts) -> ScanSignal | None:
    found = facts.resurrected
    if found is None or found.state is not GateState.UNCHECKED:
        return signal
    unchecked = f"resurrected tests unchecked: {found.detail}"
    if signal is None:
        return followup_signal("resurrected_unchecked", facts.url, unchecked)
    return ScanSignal(kind=signal.kind, summary=f"{signal.summary} ({unchecked})", payload=signal.payload)


def _owning_ticket(ref: PrRef, url: str) -> Ticket | None:
    return resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id) or PullRequest.objects.owning_ticket(
        slug=ref.slug, pr_id=ref.pr_id, pr_url=url
    )


def _critic_step(facts: FactoryFacts, ticket: Ticket, head: str) -> ScanSignal | None:
    url, critic = facts.url, facts.critic
    if critic is not None:
        unmet = unmet_items(critic)
        if not unmet:
            return followup_signal("waiting", url, "the critic passed; the merge gates will be read again")
        if bound := exhausted(ticket, unmet):
            return ask_owner(url, ticket, bound)
        return _fix_round(facts, "critic_failed", gate_rows.critic_lines(critic, unmet))
    ask_or_release(ticket, head, url)
    if not critic_is_live(ticket, head):
        contract = build_merge_quality_contract(ticket, head)
        armed = CriticDispatch.enqueue(
            ticket=ticket,
            transition=MERGE_TRANSITION,
            head_sha=head,
            contract=(
                f"{contract}\n\n{NIT_TEXT_RULE}\n\n{unchanged_since_pass_block(facts.merge_request, ticket, head)}"
            ),
        )
        if armed:
            return followup_signal("critic_armed", url, f"merge critic armed at {head[:8]}", status=_CRITIC_JUDGING)
        if parked := parked_critic(ticket, head):
            return followup_signal(parked.outcome, url, parked.detail, status=parked.detail)
    return followup_signal(
        "critic_running", url, f"the merge critic is still judging {head[:8]}", status=_CRITIC_JUDGING
    )


def _fix_round(facts: FactoryFacts, outcome: str, lines: list[str]) -> ScanSignal:
    url, ticket, head = facts.url, facts.ticket, facts.pr.head_sha
    held = "; ".join(lines)
    why = _HELD_BECAUSE[outcome]
    if facts.approved and outcome not in _REWORKED_AFTER_APPROVAL:
        # A push would reset the owner's approval, so their approved head is held for them rather than reworked.
        return followup_signal(
            outcome, url, held, status=f"{why}; the owner approved this head, so no fix round starts"
        )
    if ticket is None:
        return followup_signal(outcome, url, held, status=f"{why}; there is no ticket to fix it on")
    rework = schedule_merge_rework(ticket, url=url, head=head, lines=lines)
    state = rework.detail or (f"fix round task {rework.task.pk}" if rework.task else "fix round already scheduled")
    return followup_signal(
        outcome, url, f"{held} ({state})", status=f"{why}; {rework.detail or 'a fix round is queued'}"
    )


def _train_step(
    merge_request: GitLabMergeRequest,
    detail: RawAPIDict,
    pr: PrSummary,
    *,
    holder: Callable[[], Ticket | None],
    dropped: Callable[[str], ScanSignal | DeferredFollowup],
) -> ScanSignal | DeferredFollowup | None:
    train = scanned_train(merge_request, detail, pr.head_sha)
    if train.standing in {TrainStanding.RIDING, TrainStanding.JOINING}:
        return followup_signal("on_train", pr.url, train.detail)
    if train.standing is TrainStanding.OWN_CAR_UNKNOWN:
        return followup_signal("train_car_unknown", pr.url, train.detail)
    if train.standing is TrainStanding.DROPPED:
        return dropped(train.detail)
    if train.standing is TrainStanding.TEXT_CHANGED:
        return DeferredFollowup(partial(left_for_changed_text, merge_request, pr.url, train.detail))
    if train.standing is TrainStanding.OFF_TRAIN and holder() is None:
        return followup_signal("waiting", pr.url, "a merge train request needs a ticket to hold the text it lands")
    return None


def _deferred_fix_round(facts: FactoryFacts, outcome: str, line: str) -> DeferredFollowup:
    return DeferredFollowup(partial(_fix_round, facts, outcome, [line]))


def _conflict_step(facts: FactoryFacts, gates: MergeGates) -> DeferredFollowup | None:
    if gates.row(Gate.BRANCH).state is not GateState.MISSING:
        return None
    return DeferredFollowup(partial(_fix_round, facts, "branch_conflicts", [gate_rows.conflict_line(facts.detail)]))


def _threads_or_ci(merge_request: GitLabMergeRequest, checks: gate_rows.HeadChecks, head: str) -> ScanSignal | None:
    reason = checks.before_merge(merge_request, head)
    return followup_signal("waiting", merge_request.url, reason) if reason else None


def _approval_unreadable(pr: PrSummary) -> ScanSignal:
    return followup_signal("waiting", pr.url, f"approval at {pr.head_sha[:8]} is unreadable")


def _approval_missing_at(merge_request: GitLabMergeRequest, head: str, *, renovates: bool) -> str:
    refusal = renovate_refusal(merge_request, head) if renovates else ""
    return refusal or f"waiting for a colleague's approval at {head[:8]}"


def _unmet_before_merge(
    merge_request: GitLabMergeRequest,
    ref: PrRef,
    head: str,
    checks: gate_rows.HeadChecks,
    *,
    missing_approval: str = "",
) -> ScanSignal | None:
    if missing_approval:
        return followup_signal("waiting", merge_request.url, missing_approval)
    return _threads_or_ci(merge_request, checks, head) or _e2e_wait(merge_request, ref, head)


def _e2e_wait(merge_request: GitLabMergeRequest, ref: PrRef, head: str) -> ScanSignal | None:
    e2e = e2e_at_merge(merge_request, head, _owning_ticket(ref, merge_request.url)).row
    waiting = e2e.wait_reason(head)
    publish_gate_note(merge_request, MergeGates(head=head, rows=(e2e,)), waiting, update_only=not e2e.is_open)
    return followup_signal("waiting", merge_request.url, waiting) if waiting else None
