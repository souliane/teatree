import datetime as dt
import logging
from dataclasses import dataclass, field, replace
from typing import ClassVar

from django.utils import timezone

from teatree.approvals.approval_outcome import ApprovalOutcome
from teatree.approvals.colleague_consent import APPROVE, ColleagueApproval
from teatree.approvals.operator_merge_scope import OperatorRefusedError
from teatree.approvals.own_login_approval import OwnLoginApproval
from teatree.approvals.owner_approval import mr_authorship
from teatree.backends.gitlab.merge_request_approval import not_open_refusal
from teatree.cli.review.audit import gitlab_mr_url
from teatree.cli.review.forge_target import resolve_base_url
from teatree.cli.review.on_behalf import check_on_behalf
from teatree.config import get_effective_settings
from teatree.core.answering.on_behalf_order import consenting_people
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.backend_registry import get_backend_provider
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.forge_host_factory import host_serving
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.models import Task, Ticket
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import Consent
from teatree.core.overlay_loader import get_overlay, get_overlay_for_ticket
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.core.review.forge_actors import is_renovate_mr
from teatree.core.review.mr_outcome import ApprovalState
from teatree.core.review.review_candidate import is_self_authored
from teatree.core.review.review_flow_state import approval_review
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, approved_by, username
from teatree.forge_writer.venue import writes_with_its_own_login
from teatree.forge_writes.bot_authored_repos import Authorship
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.base import ScanSignal
from teatree.loops.enable_verdict import loop_admits
from teatree.personal_actions import RiskyAction, can_act
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

RECENT_REVIEWS = dt.timedelta(hours=48)


@dataclass(slots=True)
class OwnerReviewerScanner:
    hosts: tuple[CodeHostBackend, ...]
    owner_identities: tuple[str, ...]
    overlay_name: str
    colleague_action: ClassVar[str] = COLLEAGUE_PR_REVIEW
    name: str = field(default="factory_owner_reviewer", init=False)

    def scan(self) -> list[ScanSignal]:
        if not self.owner_identities or not can_act(RiskyAction.COLLEAGUE_APPROVE):
            return []
        signals: list[ScanSignal] = []
        for url in self._recently_reviewed():
            try:
                signals.extend(self._approve_and_add_owner(url))
            except Exception:
                logger.exception("owner reviewer: cannot judge %s, so it is left alone", url)
        return signals

    def _recently_reviewed(self) -> list[str]:
        tickets = Ticket.objects.filter(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.REVIEW_DELIVERED,
            overlay=self.overlay_name,
            tasks__phase="reviewing",
            tasks__status=Task.Status.COMPLETED,
            tasks__created_at__gte=timezone.now() - RECENT_REVIEWS,
        ).exclude(issue_url="")
        return list(tickets.order_by("pk").values_list("issue_url", flat=True).distinct())

    def _approve_and_add_owner(self, url: str) -> list[ScanSignal]:
        if (host := host_serving(url, self.hosts)) is None:
            return []
        return list(approve_reviewed(url, host=host, owner_identities=self.owner_identities).signals)


def approve_on_record(ticket: Ticket, url: str, reviewed_head: str) -> ApprovalOutcome:
    """The approval step of a recorded colleague review, run right after its comments; the scanner retries it."""
    if ticket.role != Ticket.Role.REVIEWER or ticket.overlay != FACTORY_OVERLAY:
        return ApprovalOutcome.not_attempted("this instance approves no merge request of this ticket")
    if not loop_admits(Domain.FOLLOWUP):
        return ApprovalOutcome.not_attempted("the follow-up loop is off")
    owners = tuple(get_effective_settings(ticket.overlay).user_identity_aliases)
    ordered = bool(owners) and _ordered(url, owners[0])
    allowed = ordered or (
        can_act(RiskyAction.COLLEAGUE_APPROVE) and colleague_action_allowed(OwnerReviewerScanner.colleague_action)
    )
    if not reviewed_head:
        return ApprovalOutcome.not_attempted("the review names no head")
    if not allowed:
        return ApprovalOutcome.not_attempted("the active preset holds colleague approvals and no order covers this one")
    host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), url)
    if not owners or host is None:
        return ApprovalOutcome.not_attempted("no owner login or no code host answers for this merge request")
    if ordered:
        outcome = approve_spending_order(url, host=host, owner=owners[0], reviewed_head=reviewed_head)
    else:
        outcome = approve_reviewed(url, host=host, owner_identities=owners, reviewed_head=reviewed_head)
    logger.info("owner reviewer at recording: %s %s %s", url, outcome.state, outcome.reason)
    return outcome


def approve_spending_order(url: str, *, host: CodeHostBackend, owner: str, reviewed_head: str = "") -> ApprovalOutcome:
    order = Consent.select(f"gitlab:{owner.casefold()}", url, APPROVE)
    if order is None:
        return ApprovalOutcome.not_attempted("the approval order is no longer live")
    outcome = approve_reviewed(url, host=host, owner_identities=(owner,), reviewed_head=reviewed_head)
    if outcome.landed:
        Consent.claim(order)
    return outcome


def _ordered(url: str, owner: str) -> bool:
    """*owner*'s recorded consent to approve this merge request stands in every posture; nobody else's does."""
    ref = pr_ref_from_url(url)
    key = f"gitlab:{owner.casefold()}"
    return ref is not None and key in consenting_people(url, APPROVE, typed_as=key)


def approve_reviewed(
    url: str, *, host: CodeHostBackend, owner_identities: tuple[str, ...], reviewed_head: str = ""
) -> ApprovalOutcome:
    ref = pr_ref_from_url(url)
    if ref is None:
        return ApprovalOutcome.not_attempted("the URL names no merge request")
    if (own := is_self_authored(url, host, owner_identities)) is not False:
        return ApprovalOutcome.not_attempted("it is the owner's own" if own else "its author could not be read")
    merge_request = GitLabMergeRequest.for_url(url)
    detail = merge_request.detail()
    head = str(detail.get("sha") or "")
    if why := _not_approvable_at(detail, head, reviewed_head=reviewed_head):
        return ApprovalOutcome.not_attempted(why)
    try:
        decision = approval_review(url, head, base_url=resolve_base_url(ref.slug))
    except ForgeHeadUnreadableError as unreadable:
        return ApprovalOutcome.not_attempted(str(unreadable), waits_on_review=True)
    owner = owner_identities[0]
    outcome = ApprovalOutcome.not_attempted("the review asks for no approval")
    if decision.approve and owner in approved_by(merge_request.approvals()):
        outcome = ApprovalOutcome.not_attempted(f"{owner}'s approval already stands")
    elif decision.approve:
        outcome = _approve_now(merge_request, ref, url, head, owner=owner)
        if not outcome.landed:
            return outcome
    # The write guard never edits a colleague's merge request without the writer, so its reviewer list is left as is.
    if not writes_with_its_own_login() and owner not in {username(r) for r in detail.get("reviewers") or []}:
        added = host.assign_reviewer(pr_url=url, username=owner)
        signal = _signal("owner_added" if added else "owner_not_added", url, f"reviewer {owner}")
        outcome = replace(outcome, signals=(*outcome.signals, signal))
    return outcome


def _approve_now(merge_request: GitLabMergeRequest, ref: PrRef, url: str, head: str, *, owner: str) -> ApprovalOutcome:
    """The owner's approval of *head* under a recorded consent: landed, or refused with the reason."""
    human_factory = mr_authorship(merge_request) is Authorship.HUMAN_AUTHORED
    consent = ColleagueApproval(ref.slug, ref.pr_id, owner, human_factory=human_factory, url=url)
    refusal = "" if consent.under_standing_design else check_on_behalf(ref.slug, ref.pr_id, APPROVE, scope=url)
    if refusal and consent.standing_grant() is None:
        return _refused(url, refusal)
    if refusal := _approve_as_owner(merge_request, ref, head, owner=owner):
        return _refused(url, refusal)
    landed = f"approved at {head[:8]} after a clean review"
    return ApprovalOutcome(ApprovalState.LANDED, landed, (_signal("approved", url, landed),))


def _refused(url: str, reason: str) -> ApprovalOutcome:
    return ApprovalOutcome(ApprovalState.REFUSED, reason, (_signal("approve_refused", url, reason),))


def _factory_owner() -> str:
    """The GitLab key of the factory's owner, the one person a typed consent may act as."""
    aliases = get_effective_settings(FACTORY_OVERLAY).user_identity_aliases
    return f"gitlab:{aliases[0].casefold()}" if aliases else ""


def approve_as_consented(repo: str, iid: int) -> tuple[str, int]:
    """Approve ``repo!iid`` as the one admin whose Slack order covers it, through the writer; ``(message, code)``.

    The order is spent by an approval that landed; the approval still needs a clean recorded review at the head,
    exactly as the review lane's own approval does.
    """
    url = gitlab_mr_url(resolve_base_url(repo), repo, iid)
    target = canonical_on_behalf_target(url, action=APPROVE)
    keys = consenting_people(target, APPROVE, typed_as=_factory_owner())
    if len(keys) != 1:
        why = (
            f"several admins ordered it ({', '.join(keys)}); one approval acts for one admin"
            if keys
            else "no admin order covers it; an admin's Slack message ordering the approval of this merge request does"
        )
        return f"Not approved {target}: {why}", 1
    platform, _, handle = keys[0].partition(":")
    if platform != "gitlab" or not handle:
        return f"Not approved {target}: the order names {keys[0]!r}, which is not a GitLab login", 1
    host = get_backend_provider().get_code_host_for_url(get_overlay(FACTORY_OVERLAY), url)
    if host is None:
        return f"Not approved {target}: no code host answers for {url}", 1
    outcome = approve_spending_order(url, host=host, owner=handle)
    if outcome.landed:
        return f"OK approved {target} as {handle}", 0
    if outcome.state is ApprovalState.REFUSED:
        return f"Not approved {target} as {handle}: {url}: {outcome.reason}", 1
    review_asked = "; start its review ticket so the review records one" if outcome.waits_on_review else ""
    return f"Not approved {target}: {outcome.reason}{review_asked}", 1


def _not_approvable_at(detail: RawAPIDict, head: str, *, reviewed_head: str) -> str:
    """Why the merge request *detail* reads is not one the owner approves at *head*, ``""`` when it is."""
    if refusal := not_open_refusal(detail):
        return refusal
    if not head:
        return "the merge request names no head"
    if reviewed_head and head != reviewed_head:
        return f"the head moved from the reviewed {reviewed_head[:8]} to {head[:8]}"
    return "it is a Renovate merge request" if is_renovate_mr(detail) else ""


def _approve_as_owner(merge_request: GitLabMergeRequest, ref: PrRef, head: str, *, owner: str) -> str:
    """Why the owner's approval did not land, or ``""``: through the writer, else with the personal instance's login."""
    if writes_with_its_own_login():
        return OwnLoginApproval(merge_request, owner).approve_colleague(ref, head)
    from teatree.approvals.operator_identity import OperatorIdentity

    author = username(merge_request.detail().get("author"))
    try:
        identity = OperatorIdentity.resolve(merge_request, author=author, owner=owner)
    except OperatorRefusedError as refused:
        return str(refused)
    return identity.approve_colleague(ref, head)


def _signal(outcome: str, url: str, detail: str) -> ScanSignal:
    return ScanSignal(kind=f"factory_followup.{outcome}", summary=f"{url}: {detail}", payload={"mr_url": url})
