"""One merge's repository-bound forge credential, and the one owner write (a merge or an approval) a gate decided."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from functools import wraps
from typing import TYPE_CHECKING

from teatree import forge_credentials
from teatree.config.closed_projects import refuses_write
from teatree.core.backend_protocols import ForgeMergeResult
from teatree.core.merge.errors import MergePreconditionError
from teatree.personal_actions import merges_as_the_owner
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from teatree.core.backend_protocols import PrMessage
    from teatree.core.merge.ci_rollup import CodeHostQuery


class BoundTokenScopeError(RuntimeError):
    pass


type MergeDelegate = Callable[..., ForgeMergeResult]


@dataclass(frozen=True, slots=True)
class _Delegation:
    slug: str
    merge: MergeDelegate
    account: str


class GatedWrite(StrEnum):
    """The owner writes a gate may decide; each value is the forge-write route kind the write guard classifies."""

    MERGE = "merge"
    APPROVE = "approve"


@dataclass(slots=True)
class _Gated:
    kind: GatedWrite
    project: str
    pr_id: int
    head: str
    spent: bool = False


_bound: ContextVar[tuple[str, str] | None] = ContextVar("bound_merge_token", default=None)
_delegate: ContextVar[_Delegation | None] = ContextVar("bound_merge_delegate", default=None)
_gated: ContextVar[_Gated | None] = ContextVar("gated_owner_write", default=None)


@contextmanager
def bound_merge_token(slug: str, token: str) -> Generator[None]:
    marker = _bound.set((slug.casefold(), token))
    try:
        yield
    finally:
        _bound.reset(marker)


@contextmanager
def bound_merge_delegate(slug: str, delegate: MergeDelegate, account: str) -> Generator[None]:
    """For one merge of *slug*, `delegate` makes the forge call as *account*; this process holds no credential."""
    if not account:
        msg = "a merge delegate names the account it merges as"
        raise BoundTokenScopeError(msg)
    marker = _delegate.set(_Delegation(slug.casefold(), delegate, account))
    try:
        yield
    finally:
        _delegate.reset(marker)


def bound_token_active(slug: str) -> bool:
    current = _bound.get()
    delegated = _delegate.get()
    return (current is not None and current[0] == slug.casefold()) or (
        delegated is not None and delegated.slug == slug.casefold()
    )


def delegated_merge_account(slug: str) -> str:
    delegated = _delegate.get()
    return delegated.account if delegated is not None and delegated.slug == slug.casefold() else ""


def bound_token_for(slug: str) -> str:
    current = _bound.get()
    if current is None:
        return ""
    if current[0] != slug.casefold():
        msg = f"bound merge token is for {current[0]}, not {slug.casefold()}"
        raise BoundTokenScopeError(msg)
    return current[1]


def bound_merge(
    query: "CodeHostQuery", *, expected_head_oid: str, message: "PrMessage", squash: bool
) -> ForgeMergeResult:
    slug, pr_id = query.ref.slug, query.ref.pr_id
    if refuses_write(slug):
        msg = f"closed to the factory: no merge in {slug}"
        raise MergePreconditionError(msg)
    delegated = _delegate.get()
    if delegated is not None and delegated.slug != slug.casefold():
        msg = f"bound merge delegate is for {delegated.slug}, not {slug.casefold()}"
        raise BoundTokenScopeError(msg)
    if delegated is not None:
        return delegated.merge(
            slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid, message=message, squash=squash
        )
    owned = _Gated(GatedWrite.MERGE, slug.casefold(), pr_id, expected_head_oid) if merges_as_the_owner() else None
    marker = _gated.set(owned)
    try:
        return query.backend.merge_pr_squash_bound(
            slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid, message=message, squash=squash
        )
    finally:
        _gated.reset(marker)


@contextmanager
def gated_owner_approval(project: str, pr_id: int, head: str) -> Generator[None]:
    """The one approval of *project* (canonical path) at *head* the review gate decided, sent as the owner."""
    marker = _gated.set(_Gated(GatedWrite.APPROVE, project.casefold(), pr_id, head) if head else None)
    try:
        yield
    finally:
        _gated.reset(marker)


def gated_merge() -> tuple[str, int, str] | None:
    """The project (canonical path), request and head of the merge a gate decided, while that decision stands."""
    current = _gated.get()
    if current is None or current.spent or current.kind is not GatedWrite.MERGE or not current.project:
        return None
    return current.project, current.pr_id, current.head


def sends_the_gated_write(kind: str, project: str, iid: int | None, sha: object) -> bool:
    """Whether a *kind* write of *project* (canonical path) is the one a gate decided; an approval is admitted once."""
    current = _gated.get()
    if current is None or current.spent or not current.project:
        return False
    if (current.kind, current.project, current.pr_id, current.head) != (kind, project, iid, sha):
        return False
    current.spent = current.kind is GatedWrite.APPROVE
    return True


def bind_repository_merge_token(merge: Callable[..., str]) -> Callable[..., str]:
    @wraps(merge)
    def bound(
        *,
        ref: PrRef,
        expected_head_oid: str,
        squash: bool = True,
        query: "CodeHostQuery | None" = None,
    ) -> str:
        if ref.host_kind == "gitlab" and not bound_token_active(ref.slug):
            resolution = forge_credentials.resolve_slug_token(ref.slug, forge="gitlab", credential="gitlab_token")
            if resolution.state is forge_credentials.ForgeTokenState.TOKEN:
                with bound_merge_token(ref.slug, resolution.token):
                    return merge(ref=ref, expected_head_oid=expected_head_oid, squash=squash, query=query)
        return merge(ref=ref, expected_head_oid=expected_head_oid, squash=squash, query=query)

    return bound
