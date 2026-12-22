"""Whether the OWNER authored the MR a review post targets.

The on-behalf pre-gate decides an author-side reply on the owner's OWN MR under ``own_mr_replies``
(``teatree.core.colleague_actions.AUTHOR_SIDE_ACTIONS``), but the pure resolver
depends only on :mod:`teatree.config` and cannot read a forge. This module
is the proof the resolver requires.

The author read is :func:`~teatree.cli.review.shape_gate.fetch_mr_author`,
already the one MR-author read in this package (response-cached per
``(repo, mr)``, so the gate's peek and its publish cost one GET between
them). What is NOT reused is its sibling ``is_colleague_mr``: that gate
fails OPEN — an unreadable author reads as "own MR", which merely relaxes a
prose cap. Here the same neutral would relax a CONSENT gate, so the polarity
is inverted and stated once: this module reports ``True`` only when the
author is PROVED to be the owner. An unreadable MR or an author-less payload
reports ``False``; an unresolvable posting identity still gates unless the
author is a configured alias or a bot declared for the API host.

Whose merge request it is comes from the identity home
(:meth:`~teatree.core.self_forge_identities.MergeRequestAuthor.who_wrote`), given the POSTING credential's own
``current_username``: it IS the identity the reply publishes as.
"""

from typing import TYPE_CHECKING

from teatree.cli.review.audit import gitlab_mr_url
from teatree.cli.review.shape_gate import fetch_mr_author
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.self_forge_identities import MergeRequestAuthor

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI


def owner_authored_mr(api: "GitLabAPI", repo: str, mr: int) -> bool:
    """Whether *repo*!*mr* was authored by one of the owner's own forge identities.

    The single seam the review CLI uses to prove the author-side carve-out's
    precondition. Never raises; a failed identity source contributes no proof.
    """
    author = fetch_mr_author(api, repo.replace("/", "%2F"), mr)
    if not author:
        return False
    identity = guarded_read("the posting GitLab identity", api.current_username, neutral="")
    host = guarded_read("the API host", lambda: api.base_url, neutral="")
    url = gitlab_mr_url(host.value, repo, mr) if host.value else ""
    wrote = guarded_read(
        "who wrote the merge request",
        lambda: MergeRequestAuthor.who_wrote(url, author, login=identity.value, exact_case=True),
        neutral=MergeRequestAuthor.UNKNOWN,
    )
    return wrote.value.ours


__all__ = ["owner_authored_mr"]
