"""Why a live-head read came back EMPTY, and what stays true when it does.

``fetch_live_head_sha`` returns ``""`` for every failure — no credential, no network, no
such PR — so an empty result is a NON-ANSWER, never a verdict about the head. A merge
that ALREADY LANDED is a third reason the read comes back empty. So an empty read here
is, like the causes above, most likely transient (network, rate limit, eventual
consistency right after the merge) rather than proof the branch is gone.
:func:`landed_merge_commit` does not need to know which — it is the one fact an empty
read does not settle on its own, and the keystone must establish it before diagnosing
drift, whatever emptied the read.

The credential chain below is the one the GitLab merge READ actually authenticates from:
an httpx client reading ``GITLAB_TOKEN`` env-first, then the overlay's
``gitlab_token_pass_key`` route.
"""

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.core.merge.ci_rollup import CodeHostQuery

READ_CREDENTIAL_ENV_VARS = ("GITLAB_TOKEN",)
READ_CREDENTIAL_NON_ENV_SOURCE = "the `pass` entry routed by `gitlab_token_pass_key`"


def landed_merge_commit(query: "CodeHostQuery") -> str:
    """The commit a merge that ALREADY LANDED produced, or ``""``.

    The question an empty head read leaves open and the drift diagnosis assumes
    away. Only a forge that reports MERGED *and* names the resulting commit
    answers it: a merged state with no commit oid is another degraded payload, so
    it yields ``""`` and the caller keeps its fail-closed refusal rather than
    recording a merge it cannot point at.
    """
    state = query.pr_merge_state()
    return state.merge_commit_oid if state.is_merged else ""


def read_credential_state() -> str:
    """What this venue was actually READ to carry for the forge reads.

    States which credentials this process holds rather than asserting a cause, and
    names the non-env fallback an unset variable did NOT rule out — so an absent
    env var reads as evidence, never proof. Shared by every surface that reports a
    forge read it could not complete, so none of them has to describe the chain
    itself and then drift from it.
    """
    present = [name for name in READ_CREDENTIAL_ENV_VARS if os.environ.get(name, "")]
    if present:
        return (
            f"an ambient credential IS present here ({', '.join(present)}), so a missing credential "
            f"is not the cause — the forge itself did not answer (network, rate limit, a revoked "
            f"token, or no PR of that number in that repo)"
        )
    return (
        f"this venue carries none of {', '.join(READ_CREDENTIAL_ENV_VARS)}, the credentials the merge "
        f"read transport authenticates from — which is what a `docker compose exec` shell looks "
        f"like, since the entrypoint exports the token into the role process tree only and a "
        f"fresh exec inherits the image env instead. That is evidence, not proof: the transport "
        f"also falls back to {READ_CREDENTIAL_NON_ENV_SOURCE}"
    )


def unreadable_head_advisory() -> str:
    """The likely cause of an empty live-head read in THIS venue, plus the CLEAR's state."""
    return (
        f"An empty read is a non-answer, not a verdict about the head: {read_credential_state()}. "
        f"This refusal consumes nothing — the CLEAR stays actionable, so a venue whose forge reads work "
        f"(the authed loop) merges it unchanged on a later tick."
    )
