"""The SHA-bind predicate: a merge may only execute against the cleared tree.

The canonical, reusable equality check the merge keystone's SHA-bind gate runs
(§17.4.3 step 2): a merge executes only against the exact head SHA the review
clearance was recorded at. Any new push moves the live head off the cleared SHA
and this returns ``False`` — clearance is invalidated until re-cleared. Extracted
so the merge precondition uses a named predicate instead of an anonymous ``!=``.
"""

from collections.abc import Callable

from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.git_sha import is_full_git_sha


def verify_sha_bound(cleared_sha: str, live_sha: str) -> bool:
    """True iff the live head SHA equals the SHA the clearance was recorded at.

    Both sides are canonicalised to lowercase full hex at the boundary, so a
    mixed-case forge ``headRefOid`` can never silently fail the bind. An empty
    ``cleared_sha`` or ``live_sha`` is never bound — a blank SHA vouches for
    nothing.
    """
    cleared = cleared_sha.strip().lower()
    live = live_sha.strip().lower()
    return bool(cleared) and cleared == live


def read_at_bound_head[T](head: str, read_head: Callable[[], str], read: Callable[[], T]) -> T:
    if is_full_git_sha(head.strip().lower()) and verify_sha_bound(head, read_head()):
        return _still_at(head, read_head, read)
    raise _unverified(head)


def read_at_live_head[T](read_head: Callable[[], str], read: Callable[[], T]) -> tuple[str, T]:
    head = read_head()
    if is_full_git_sha(head.strip().lower()):
        return head, _still_at(head, read_head, read)
    raise _unverified(head)


def _still_at[T](head: str, read_head: Callable[[], str], read: Callable[[], T]) -> T:
    evidence = read()
    if verify_sha_bound(head, read_head()):
        return evidence
    raise _unverified(head)


def _unverified(head: str) -> EvidenceUnavailableError:
    return EvidenceUnavailableError(
        f"the reviewed head {head or '(missing)'} could not be verified before and after the read"
    )
