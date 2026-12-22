"""``t3 review approve`` on GitHub: the consenting person's own approval, taken by the forge writer's owner verb.

The writer holds the person's GitHub token and writes on their rung; this side names the person, the live head and
the act, and refuses before asking the writer what GitHub itself would refuse.
"""

import os
import time
from typing import cast

from django.tasks import TaskResultStatus, task

from teatree.approvals.person_act import PersonAct, writer_answer
from teatree.cli.review.operator_target import ApprovalTarget, consenting_operator
from teatree.core.answering.on_behalf_order import consents
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.models import OnBehalfApproval, OperatorIdentity
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.operator_identity import current_identity, verified_identity
from teatree.core.operator_auth.dashboard_roles import may_use_forge_account
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError, read_forge_head
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.forge_writer.owner_request import OwnerRequest, Verb
from teatree.forge_writer.receipt_seal import ReceiptSealError
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.task_queues import CHEAP_TASK_QUEUE
from teatree.utils.run import CommandFailedError


class _RefusedError(Exception):
    pass


_START_WITHIN_SECONDS = 12.0
_WAIT_SECONDS = 60.0
_POLL_SECONDS = 0.1


def _person(target: ApprovalTarget, action: str, *, verified_request: bool) -> tuple[OnBehalfApproval, str, str]:
    scope = target.scope(action)
    if (
        not verified_request
        and not consents(scope, action).exists()
        and consents(canonical_on_behalf_target(f"{target.repo}!{target.number}", forge="gitlab"), action).exists()
    ):
        msg = (
            f"the consent to {action} {target.repo}!{target.number} was given for the GitLab merge request, "
            f"not this GitHub pull request; record one for {scope}"
        )
        raise _RefusedError(msg)
    consent, identity = consenting_operator(target, action, verified_request=verified_request)
    person, login = identity.on("gitlab"), identity.on("github")
    if person is None or login is None:
        msg = f"{consent.approver_id} needs both a GitLab and a GitHub login registered to approve on GitHub"
        raise _RefusedError(msg)
    return consent, person.handle, login.handle


def _relay() -> ForgeWriterRelay:
    if (relay := ForgeWriterRelay.for_venue()) is None:
        msg = "the forge writer socket is not configured; nothing was written"
        raise _RefusedError(msg)
    return relay


def _read_author_and_head(url: str) -> tuple[str, str]:
    if (host := code_host_for_url(url)) is None:
        msg = f"no bot token and no App read token reads {url}"
        raise ForgeHeadUnreadableError(msg)
    return host.get_pr_author(pr_url=url), read_forge_head(url).head_sha


def _read_target(target: ApprovalTarget) -> tuple[str, str]:
    try:
        return _read_author_and_head(target.url)
    except (ForgeHeadUnreadableError, CommandFailedError) as unread:
        msg = f"{target.repo}#{target.number} could not be read ({unread}); nothing was written"
        raise _RefusedError(msg) from unread


def _publish(target: ApprovalTarget, caller: str | None) -> tuple[str, int]:
    try:
        verified_request = caller is not None and bool(current_identity())
        author, head = _read_target(target) if verified_request else ("", "")
        if verified_request and caller is not None and (refusal := target.refusal(caller, author)):
            return f"Refusing to approve #{target.number}: {refusal}", 1
        consent, account, login = _person(target, "approve", verified_request=verified_request)
        relay = _relay()
        if not verified_request:
            author, head = _read_target(target)
            if caller is not None and (refusal := target.refusal(caller, author)):
                return f"Refusing to approve #{target.number}: {refusal}", 1
        if author.casefold() == login.casefold():
            return f"{login} wrote {target.repo}#{target.number}, and GitHub never lets an author approve", 1
        request = OwnerRequest(Verb.APPROVE, target.repo, target.number, head, account, forge="github")
        return writer_answer(request, lambda: PersonAct(relay).perform(request, selected=consent))
    except (_RefusedError, PermissionError, ReceiptSealError) as refused:
        return str(refused), 1


@task(queue_name=CHEAP_TASK_QUEUE, priority=10)
def _worker_approval(repo: str, number: int, identity_id: int, key: str, start_before: float) -> tuple[str, int]:
    if os.environ.get(ROLE_SETTING) != Role.WORKER or time.time() >= start_before:
        return "The worker could not start this approval in time. No approval was sent.", 1
    identity = OperatorIdentity.objects.active().select_related("user").filter(pk=identity_id).first()
    if identity is None or identity.key != key or not may_use_forge_account(identity.user):
        return "The signed-in operator no longer has the registered forge identity.", 1
    with verified_identity(key):
        return _publish(ApprovalTarget.resolve(repo, number, "github"), key)


def _request_worker(target: ApprovalTarget, key: str) -> tuple[str, int]:
    identity = OperatorIdentity.objects.of(key, active=True)
    if identity is None or not may_use_forge_account(identity.user):
        return "Approval requires an active operator with a registered forge identity.", 1
    started = time.monotonic()
    result = _worker_approval.enqueue(target.repo, target.number, identity.pk, key, time.time() + _START_WITHIN_SECONDS)
    while time.monotonic() - started < _WAIT_SECONDS:
        result.refresh()
        if result.status == TaskResultStatus.SUCCESSFUL:
            message, code = cast("tuple[str, int]", result.return_value)
            return message, code
        if result.status == TaskResultStatus.FAILED:
            return "The worker could not report the outcome of this approval.", 1
        time.sleep(_POLL_SECONDS)
    if result.status == TaskResultStatus.READY:
        return "The worker could not start this approval in time. No approval was sent.", 1
    return "The worker is still processing the approval. Check the pull request for its outcome.", 1


def publish_github_approval(target: ApprovalTarget, action: str, caller: str | None) -> tuple[str, int]:
    if action != "approve":
        return "GitHub has no call that takes an approval back: dismiss the review on the pull request instead", 1
    if os.environ.get(ROLE_SETTING) == Role.MCP and caller is not None and (key := current_identity()):
        return _request_worker(target, key)
    return _publish(target, caller)
