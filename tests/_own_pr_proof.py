"""Steer the proof that a merge request is ours where the identity home builds it."""

from collections.abc import Iterable
from contextlib import AbstractContextManager
from unittest.mock import patch

from teatree.core.self_forge_identities import OwnPrProof


def proof_reads(
    *, own: bool | None, identities: Iterable[str] = ("alice",), confirmed: bool = True
) -> AbstractContextManager[object]:
    proof = OwnPrProof(own=own, confirmed=confirmed, identities=frozenset(identities))
    return patch.object(OwnPrProof, "for_author", return_value=proof)
