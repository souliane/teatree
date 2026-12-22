"""Whether the loop may decide on a merge request: the forge's own read of it, never a delivery's claim."""

from typing import TYPE_CHECKING

from teatree.core.intake.forge_payload import author_of
from teatree.core.overlay_ownership import owns_forge_item
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.loop.scanners.base import ours_to_fix
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend


class OwnershipUnreadError(Exception):
    """The forge did not answer for a merge request's author and labels, so nothing may be decided on it yet."""


def ours_to_decide(host: "CodeHostBackend", url: str) -> bool:
    """Whether the forge's own read of the merge request at *url* says the loop may decide on it.

    The author and the labels come from the forge, never from a delivery: an author a person owns and a box label that
    is not this box's refuse. A read that failed raises, so a delivery retries rather than drop its decision.
    """
    if (ref := pr_ref_from_url(url)) is None:
        return False
    if not (facts := host.fetch_pr_ownership_facts(slug=ref.slug, pr_id=ref.pr_id)):
        msg = f"the forge returned no author or labels for {url}"
        raise OwnershipUnreadError(msg)
    author = author_of(facts)
    authorship = MergeRequestAuthor.who_wrote(url, author, login=MergeRequestAuthor.our_login(host, url))
    return ours_to_fix(url, author, authorship=authorship) and owns_forge_item(facts)
