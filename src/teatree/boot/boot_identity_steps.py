"""The two identity steps of the boot settle stage; the merge account's refusal is the one failure they re-raise."""

from collections.abc import Callable

from teatree.boot.commit_identity_boot import MergeAccountIdentityError, NoCommitIdentityError, settle_commit_identity
from teatree.core.operator_auth.forge_identity_derivation import NoForgeIdentityError, settle_forge_identities

type Line = Callable[[str], None]


def settle_commit_identity_step(say: Line, complain: Line) -> None:
    try:
        if filled := settle_commit_identity():
            say(f"factory-init: {filled}")
    except NoCommitIdentityError as missing:
        complain(f"factory-init: WARN no factory commit identity: {missing}")
    except MergeAccountIdentityError as refused:
        complain(f"factory-init: FATAL {refused}")
        raise


def settle_forge_identity_step(say: Line, complain: Line) -> None:
    try:
        say(f"factory-init: {settle_forge_identities()}")
    except NoForgeIdentityError as missing:
        complain(f"factory-init: WARN the forge hooks have no derived own logins: {missing}")
