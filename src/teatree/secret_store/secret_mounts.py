"""What each deployed role mounts at ``FACTORY_SECRET_DIR``, read from the registry rows' readers.

The instance's own secrets are keys of one Secret, projected key by key; a person's own secrets are one Secret per
kind, projected whole, since their keys name people. What the dashboard's own set-up stores is a Secret apart, so the
secret writer never needs a right on the instance's. The manifests are checked against this module.
"""

from dataclasses import dataclass

from teatree.deploy_roles import Role
from teatree.secret_store.secret_registry import EVERY_MOUNTING_ROLE, REGISTRY, WEBHOOK_RECEIVER_ALONE
from teatree.secret_store.user_secret_ids import STORED_KINDS, user_secret_owners

FACTORY_SECRETS = "factory-secrets"
#: Not ``user_secret_ids.USER_PREFIX``, the prefix of the ids it holds, so the Secret never reads as one person's.
PERSONAL_SECRETS_PREFIX = "factory-personal-"


#: Projected after ``factory-secrets``, so what the set-up stored wins over the same id put in by hand.
SET_UP_SECRETS = "factory-sign-in"
SET_UP_IDS = frozenset(row.ids.cluster for row in REGISTRY if row.set_up)


def personal_secrets(kind: str) -> str:
    return f"{PERSONAL_SECRETS_PREFIX}{kind}"


PERSONAL_SECRETS = tuple(personal_secrets(kind) for kind in STORED_KINDS)


def personal_secrets_holding(secret_id: str) -> str:
    """The Secret a person's own secret *secret_id* is a key of; refused unless the id names exactly one owner."""
    owners = user_secret_owners(secret_id)
    if len(owners) != 1:
        msg = f"{secret_id} is not one person's secret"
        raise ValueError(msg)
    return personal_secrets(owners[0][0])


#: Every Secret the secret writer stores in.
WRITTEN_SECRETS = (*PERSONAL_SECRETS, SET_UP_SECRETS)


def written_secret_holding(secret_id: str) -> str:
    """The Secret the writer stores *secret_id* in; refused for any id that is neither a set-up's nor one person's."""
    return SET_UP_SECRETS if secret_id in SET_UP_IDS else personal_secrets_holding(secret_id)


@dataclass(frozen=True, slots=True)
class RoleMounts:
    keys: frozenset[str]
    personal: frozenset[str]
    #: The set-up's Secret, projected whole, for a role that reads what a set-up stored.
    set_up: frozenset[str] = frozenset()

    @classmethod
    def of(cls, role: Role) -> "RoleMounts":
        rows = [row for row in REGISTRY if role in row.readers and row.ids.cluster]
        return cls(
            frozenset(row.ids.cluster for row in rows if row.user_kind is None),
            frozenset(personal_secrets(row.user_kind) for row in rows if row.user_kind is not None),
            frozenset(SET_UP_SECRETS for row in rows if row.set_up),
        )


#: The public receiver mounts its webhook secrets and the database URL only, so it is no default reader of the rest.
MOUNTING_ROLES = EVERY_MOUNTING_ROLE | WEBHOOK_RECEIVER_ALONE
