"""Why the factory leaves a merge request unreviewed: the one place an overlay's exclusion is asked, on one input."""

from typing import TYPE_CHECKING

from teatree.core.intake.forge_payload import author_of, source_branch_of
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.overlay import OverlayBase

UNREAD_SOURCE_BRANCH = "its source branch could not be read, so it is left alone until it can be"


def _forge_facts(url: str, host: "CodeHostBackend | None") -> RawAPIDict:
    ref = pr_ref_from_url(url)
    return {} if host is None or ref is None else host.fetch_pr_ownership_facts(slug=ref.slug, pr_id=ref.pr_id)


def exclusion_reason(
    overlay: "OverlayBase | None", url: str, payload: RawAPIDict, *, host: "CodeHostBackend | None" = None
) -> str:
    """Why the merge request at *url* is not reviewed, else ``""``; its branch is *payload*'s, else *host* is read."""
    if overlay is None:
        return ""
    facts = payload if source_branch_of(payload) else _forge_facts(url, host)
    if not (branch := source_branch_of(facts)):
        return UNREAD_SOURCE_BRANCH
    return overlay.review_exclusion({"web_url": url, "author": {"username": author_of(facts)}, "source_branch": branch})
