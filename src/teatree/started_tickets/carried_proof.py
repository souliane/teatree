"""The proof the git guard accepts for a fast-forward of a branch an earlier namespace named."""

import logging

from teatree.core.forge_push_refs import BranchRef
from teatree.hooks import push_proof

logger = logging.getLogger(__name__)


def leave_carried_proof(address: str, branch: BranchRef, sha: str) -> None:
    try:
        push_proof.mint_carried(push_proof.account_home(), address=address, ref=branch.qualified, sha=sha)
    except OSError:
        logger.exception("No proof could be left for the git guard, so it will refuse %s", branch.name)
