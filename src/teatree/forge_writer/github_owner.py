"""The writer's GitHub side of a person's approve and merge: their own token, and the pull request read at its head.

GitHub keeps no owner pool: the act is written with the person's own GitHub token (their user secret), read
again for every request. The live read answers in the shape the head gates read (``detail``, ``pipelines``,
``discussions``), so the gates stay one set across both forges; approvals at the head are the reviews whose latest
word per reviewer is an approval of exactly that commit.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Self, cast

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.merge_checks import required_reviews, required_rollup
from teatree.backends.github.pull_detail import approvers_at_head, pull_detail
from teatree.backends.github.review_threads import count_unresolved_review_threads
from teatree.core.backend_protocols import rollup_query_failed
from teatree.core.intake.forge_payload import login_of
from teatree.core.merge.github_checks import github_checks_verdict
from teatree.forge_identity.introspect_github import token_facts
from teatree.forge_writer.secret_fetch import fetch_secret
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.forge_writer.user_fallback import UserGrant
from teatree.secret_store.secret_registry import user_secret_id
from teatree.secret_store.secret_value import one_line_value
from teatree.types import RawAPIDict

#: A required-checks verdict as the status of the one head "pipeline" the gates select.
_PIPELINE_STATUS = {"green": "success", "failed": "failed", "pending": "running"}


@dataclass(slots=True)
class GitHubPersonStore:
    """*account*'s own GitHub token; the grant's handle is the GitHub login the token signs in as."""

    account: str

    def holds(self, account: str) -> bool:
        return account.casefold() == self.account.casefold()

    def grant(self) -> UserGrant:
        container = user_secret_id("github", self.account)
        try:
            token = one_line_value(fetch_secret(container))
            facts = token_facts(token)
            login = str(cast("RawAPIDict", api_get("user", token=token)).get("login") or "")
        except Exception as exc:
            msg = f"{self.account}'s own GitHub token could not be read or verified ({type(exc).__name__})"
            raise NoWriteTokenError(msg) from exc
        if not login:
            msg = f"{self.account}'s own GitHub token names no login"
            raise NoWriteTokenError(msg)
        return UserGrant(login.casefold(), token, {}, date.max, container, facts, every_project=True)

    @staticmethod
    def path_for(project_ref: str) -> str:
        return project_ref

    def token_for(self, project_ref: str) -> str:
        _ = project_ref
        return self.grant().token

    @staticmethod
    def refresh_soon() -> None:
        return None


@dataclass(frozen=True, slots=True)
class GitHubLiveMergeRequest:
    detail: RawAPIDict
    pipelines: list[RawAPIDict]
    discussions: list[RawAPIDict]
    approvals: RawAPIDict
    reviews: list[RawAPIDict] = field(default_factory=list)

    @classmethod
    def read(cls, project: str, number: int, token: str) -> Self:
        pull = api_get(f"repos/{project}/pulls/{number}", token=token)
        if not isinstance(pull, dict):
            raise TypeError(project)
        reviews = api_get_paginated(f"repos/{project}/pulls/{number}/reviews?per_page=100", token=token, strict=True)
        unresolved = count_unresolved_review_threads(repo=project, pr_iid=number, token=token)
        base = str(cast("RawAPIDict", pull.get("base") or {}).get("ref") or "")
        required = required_reviews(project, base, token=token) if base else None
        if unresolved is None:
            raise ValueError(project)
        head = str(cast("RawAPIDict", pull.get("head") or {}).get("sha") or "")
        rollup = required_rollup(project, number, token=token)
        status = "unreadable" if rollup_query_failed(rollup) else _PIPELINE_STATUS[github_checks_verdict(rollup)]
        return cls(
            detail=pull_detail(pull),
            pipelines=[{"id": 0, "sha": head, "status": status, "source": "push"}],
            discussions=[{"notes": [{"resolvable": True, "resolved": False}]} for _ in range(unresolved)],
            approvals={"required_reviews": required},
            reviews=[review for review in reviews if isinstance(review, dict)],
        )

    @property
    def head(self) -> str:
        return str(self.detail.get("sha") or "")

    @property
    def author(self) -> str:
        return login_of(self.detail.get("author"))

    @property
    def required_reviews(self) -> int | None:
        required = self.approvals.get("required_reviews")
        return required if isinstance(required, int) else None

    def merged_at(self, head: str) -> bool:
        return self.detail.get("state") == "merged" and self.head == head

    def approvers_at_head(self) -> set[str]:
        return approvers_at_head(self.reviews, self.head)


__all__ = ["GitHubLiveMergeRequest", "GitHubPersonStore"]
