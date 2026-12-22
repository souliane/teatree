"""Forge-neutral summary of a self-authored open PR and the port that lists them."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from teatree.core.modelkit.forge_readability import CHECKS_FAILED

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

#: The required-checks verdicts that say the head has not settled: the author is
#: about to replace it, so a review dispatched now lands on a tree nobody merges.
UNSETTLED_CHECK_VERDICTS = frozenset({"pending", CHECKS_FAILED})


@dataclass(frozen=True, slots=True)
class PrSummary:
    """Decoded subset of a merge request's forge payload, plus the head's required-checks standing.

    ``checks_unsettled`` is the one field the forge payload does not carry: the
    adapter stamps it from the head's required-checks verdict so the scanner
    reads one already-resolved answer instead of probing the forge.
    """

    slug: str
    number: int
    head_sha: str
    is_draft: bool
    changed_files: tuple[str, ...]
    url: str = ""
    title: str = ""
    author: str = ""
    checks_unsettled: bool = False


@runtime_checkable
class SelfPrApi(Protocol):
    """Adapter listing self-authored open PRs — mockable in tests."""

    def list_open_self_prs(self, *, slug: str) -> list[PrSummary]: ...  # pragma: no branch


def self_review_login(host: "CodeHostBackend") -> str:
    """The login whose open pull requests are self-reviewed: the overlay's answer, else the forge's current user."""
    from teatree.core.overlay_loader import get_all_overlays

    hooks = (overlay.self_review_author for overlay in get_all_overlays().values())
    self_review_author = next((hook for hook in hooks if hook is not None), None)
    return (host.current_user() if self_review_author is None else self_review_author(host)).strip()
