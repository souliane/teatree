"""Resolve a review target to the operator whose forge grant may act on it."""

from dataclasses import dataclass
from uuid import uuid4

from django.db import transaction

from teatree.cli.review.audit import gitlab_mr_url
from teatree.cli.review.forge_target import resolve_base_url
from teatree.cli.review.operator_approval import OperatorApprover
from teatree.core.answering.on_behalf_order import authorize_on_behalf, consenting_people
from teatree.core.merge.attestation import approval_refusal
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.core.models import OnBehalfApproval, OperatorIdentity, PullRequest, Ticket
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import Consent
from teatree.core.models.operator_identity import canonical_operator_key, current_identity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of, may_use_forge_account
from teatree.core.operator_auth.grant_renewal import OperatorOAuthUnavailableError
from teatree.core.operator_auth.operator_oauth import operator_access_token
from teatree.url_classify import ShortMergeRequest
from teatree.utils.forge import pull_request_url
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url


@dataclass(frozen=True, slots=True)
class ApprovalTarget:
    repo: str
    number: int
    forge: str
    url: str
    base_url: str = ""

    @classmethod
    def resolve(cls, repo: str, number: int, forge: str) -> "ApprovalTarget":
        if forge == "gitlab":
            try:
                base = resolve_base_url(repo)
            except EvidenceUnavailableError as error:
                message = f"Cannot resolve the configured GitLab host for {repo}"
                raise ValueError(message) from error
            target = cls(repo, number, forge, gitlab_mr_url(base, repo, number), base)
            target.ref()
            return target
        return cls(repo, number, forge, pull_request_url(forge, repo, number))

    def ref(self) -> PrRef:
        ref = pr_ref_from_url(self.url)
        if ref is None or not ref.authority:
            message = f"Cannot resolve the configured {self.forge_label} host for {self.repo}"
            raise ValueError(message)
        return ref

    @property
    def forge_label(self) -> str:
        return "GitLab" if self.forge == "gitlab" else "GitHub"

    def scope(self, action: str) -> str:
        return canonical_on_behalf_target(self.url, forge=self.forge, action=action)

    def refusal(self, caller: str, author: str) -> str:
        identity = OperatorIdentity.objects.of(caller) if current_identity() else None
        login = identity.on(self.forge) if identity is not None else None
        return approval_refusal(caller, target=self.ref(), author=author, forge_login=login.handle if login else "")


@dataclass(frozen=True, slots=True)
class ReviewRequester:
    key: str
    slack_user_id: str
    channel: str


def _matching_ticket(mr_url: str) -> Ticket | None:
    short = ShortMergeRequest.parse(mr_url)
    ref = ApprovalTarget.resolve(short.slug, short.pr_id, short.host_kind).ref() if short else pr_ref_from_url(mr_url)
    if ref is None or not ref.authority:
        return None

    def matches(url: str) -> bool:
        return ref.same_target(pr_ref_from_url(url))

    authored = {row.ticket_id: row.ticket for row in PullRequest.objects.recording_rows(ref) if matches(row.url)}
    if len(authored) > 1:
        message = f"review target {mr_url} has multiple owning tickets"
        raise ValueError(message)
    if authored:
        return next(iter(authored.values()))
    reviewed = [
        ticket
        for ticket in Ticket.objects.exclude(issue_url="").only("issue_url", "requested_by")
        if matches(ticket.issue_url)
    ]
    if len(reviewed) > 1:
        message = f"review target {mr_url} has multiple requester tickets"
        raise ValueError(message)
    return reviewed[0] if reviewed else None


def review_requester(mr_url: str, *, owner_id: str, owner_channel: str) -> ReviewRequester:
    key = requester_key_for_mr(mr_url)
    if not key:
        return ReviewRequester("", owner_id, owner_channel)
    identity = OperatorIdentity.objects.of(key, active=True)
    if identity is None or not may_use_forge_account(identity.user):
        message = f"requester {key} has no active operator login"
        raise ValueError(message)
    slack = identity.on("slack")
    return ReviewRequester(key, slack.handle if slack is not None else "", "")


def requester_key_for_mr(mr_url: str) -> str:
    ticket = _matching_ticket(mr_url)
    return canonical_operator_key(ticket.requested_by) if ticket is not None and ticket.requested_by else ""


def _sole_consenting_key(target: str, action: str) -> str:
    keys = consenting_people(target, action)
    remedy = f"`t3 review approve-on-behalf {target} {action} --approver <platform:handle>`"
    if not keys:
        message = f"No consent for {action} on {target}: record one with {remedy}"
        raise PermissionError(message)
    if len(keys) > 1:
        message = f"Several operators consented to {action} on {target} ({', '.join(keys)}); leave exactly one"
        raise PermissionError(message)
    consent = Consent.select(keys[0], target, action)
    spelled = consent.approver_id if consent is not None else keys[0]
    try:
        canonical = canonical_operator_key(spelled)
    except ValueError:
        canonical = ""
    if canonical != spelled:
        message = f"Consent approver {spelled!r} is not canonical platform:handle; re-record it with {remedy}"
        raise PermissionError(message)
    return keys[0]


def _record_request(scope: str, key: str, identity: OperatorIdentity) -> OnBehalfApproval:
    with transaction.atomic():
        OperatorIdentity.objects.select_for_update().get(pk=identity.pk)
        if consent := Consent.select(key, scope, "approve"):
            return consent
        [consent] = authorize_on_behalf(scope, ("approve",), key, source=f"mcp:{uuid4()}")
        return consent


def consenting_operator(
    target: ApprovalTarget, action: str, *, verified_request: bool = False
) -> tuple[OnBehalfApproval, OperatorIdentity]:
    scope = target.scope(action)
    caller = current_identity()
    requested_by = requester_key_for_mr(target.url)
    if caller and requested_by and not OperatorIdentity.objects.same_person(caller, requested_by):
        message = f"No consent from {caller} for {action} on {scope} as its requester {requested_by}"
        raise PermissionError(message)
    key = requested_by or caller or _sole_consenting_key(scope, action)
    identity = OperatorIdentity.objects.of(key)
    if identity is None or not may_use_forge_account(identity.user):
        message = f"{key} has no active operator login"
        raise PermissionError(message)
    consent = Consent.select(key, scope, action)
    if (
        consent is None
        and caller
        and verified_request
        and action == "approve"
        and dashboard_role_of(identity.user) is DashRole.COLLABORATOR
    ):
        consent = _record_request(scope, key, identity)
    if consent is None:
        message = f"No consent from {key} for {action} on {scope}"
        raise PermissionError(message)
    return consent, identity


def resolve_operator(
    target: ApprovalTarget, action: str, *, verified_request: bool = False
) -> tuple[OperatorApprover, str]:
    consent, identity = consenting_operator(target, action, verified_request=verified_request)
    if (forge_identity := identity.on(target.forge)) is None:
        message = f"{consent.approver_id} has no {target.forge_label} operator login"
        raise PermissionError(message)
    try:
        token = operator_access_token(identity.user, target.forge, consent=consent)
    except (OperatorOAuthUnavailableError, PermissionError) as error:
        message = f"{consent.approver_id}: {error}"
        raise PermissionError(message) from error
    return OperatorApprover(consent.approver_id, forge_identity.key, consent), token
