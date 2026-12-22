"""The PR's live description, as the forge serves it: the rubric regrade compares its digest.

A finding about the MR description is fixed by editing the description, which moves no head.
The description is read through the same forge read the merge path uses
(:meth:`~teatree.core.merge.ci_rollup.CodeHostQuery.pr_message`), so a comparison is made against what the
forge serves, never against anyone's word. The text counts only when the forge's own answer names the PR/MR
that was asked about.
"""

import logging
from typing import TYPE_CHECKING

from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.backend_protocols import PrMessage
    from teatree.core.merge.ci_rollup import CodeHostQuery

logger = logging.getLogger(__name__)


def description_of(message: "PrMessage | None", ref: PrRef) -> str | None:
    """The body of *message* when it is the answer about *ref*, else ``None``.

    A forge that reported no address, or an address of another repository, another number or
    another forge, did not describe the PR/MR that was asked about, so its text proves nothing about it.
    """
    if message is None:
        return None
    named = pr_ref_from_url(message.url) if message.url else None
    if named is None or not named.same_pr(ref):
        logger.warning("description_of: the forge answered for %r, not %s#%d", message.url, ref.slug, ref.pr_id)
        return None
    return message.body


def live_description_at(
    *, slug: str, pr_id: int, host_kind: str = "gitlab", query: "CodeHostQuery | None" = None
) -> str | None:
    """The description of *slug*``#``*pr_id* as the forge serves it now, or ``None`` when unreadable.

    ``None`` is distinct from an empty description, so a failed or timed-out read, or an answer
    about another PR/MR, refuses instead of comparing against nothing. *query* is a read the caller
    already holds for this PR/MR (the merge path); otherwise one is opened here.
    """
    from teatree.core.merge.ci_rollup import CodeHostQuery

    ref = PrRef(slug=slug, pr_id=pr_id, host_kind=host_kind)
    try:
        message = (query or CodeHostQuery.for_ref(ref)).pr_message()
    except Exception:
        logger.warning("live_description_at: could not read the description of %s#%d", slug, pr_id, exc_info=True)
        return None
    return description_of(message, ref)


__all__ = ["description_of", "live_description_at"]
