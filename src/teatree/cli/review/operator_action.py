"""``t3 review approve`` / ``unapprove``: the one route, through a consenting operator's forge grant."""

from collections.abc import Callable
from typing import cast

from teatree.cli.review.operator_approval import publish_operator_approval
from teatree.cli.review.operator_target import ApprovalTarget, resolve_operator
from teatree.cli.review.service import ReviewService
from teatree.cli.review.shape_gate import fetch_mr_author
from teatree.core.answering.on_behalf_order import consents
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.host_kind import forge_for_repo_slug
from teatree.core.modelkit.gate_registry import CONSENTED_APPROVE, GITHUB_OPERATOR_APPROVE, get_resolver
from teatree.core.models.operator_identity import current_identity
from teatree.utils.forge import normalize_forge


def _forge(repo: str, flag: str) -> str:
    if not flag:
        return forge_for_repo_slug(repo) or "gitlab"
    if forge := normalize_forge(flag):
        return forge
    message = f"unknown forge {flag!r}; valid: github, gitlab"
    raise ValueError(message)


def _consented_approve() -> Callable[[str, int], tuple[str, int]] | None:
    try:
        return cast("Callable[[str, int], tuple[str, int]]", get_resolver(CONSENTED_APPROVE))
    except KeyError:
        return None


def _github_approval(target: ApprovalTarget, action: str, caller: str | None) -> tuple[str, int]:
    try:
        approve = cast(
            "Callable[[ApprovalTarget, str, str | None], tuple[str, int]]", get_resolver(GITHUB_OPERATOR_APPROVE)
        )
    except KeyError:
        return "no GitHub approval route is installed on this instance; nothing was written", 1
    return approve(target, action, caller)


def run_operator_action(
    repo: str, number: int, action: str, forge: str, *, caller: str | None = None
) -> tuple[str, int]:
    """Carry out an operator's consent through their own grant or the overlay's delegated approval route."""
    try:
        resolved = _forge(repo, forge)
        target = ApprovalTarget.resolve(repo, number, resolved)
        if resolved == "github":
            return _github_approval(target, action, caller)
        if caller is not None:
            reader = ReviewService(ReviewService.get_gitlab_token(repo), repo=repo, base_url=target.base_url)
            author = fetch_mr_author(reader.api, repo.replace("/", "%2F"), number)
            if refusal := target.refusal(caller, author):
                return f"Refusing to approve !{number}: {refusal}", 1
        if (
            not current_identity()
            and action == "approve"
            and consents(target.scope(action), action).exists()
            and (approve := _consented_approve()) is not None
        ):
            return approve(repo, number)
        approver, token = resolve_operator(target, action, verified_request=caller is not None)
    except (ValueError, PermissionError, MergePreconditionError) as error:
        return str(error), 1
    service = ReviewService(token, repo=repo, base_url=target.base_url, oauth=True)
    return publish_operator_approval(service, repo, number, action, approver)
