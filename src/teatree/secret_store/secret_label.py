"""What one row of the secret registry says: its label, where its value is kept, who reads it and for how long."""

import re
from dataclasses import dataclass
from enum import StrEnum

from teatree.deploy_roles import Role
from teatree.secret_store.user_secret_ids import LABEL_SEPARATOR, LABELLED_KINDS, STORED_KINDS, user_pattern


class Store(StrEnum):
    READ_BY_ID = "secret-manager"
    REFERENCE = "secret-manager-reference"
    SEED = "secret-manager-seed"
    ENTRY = "store-entry"


class SecretStore(StrEnum):
    HOST = "host"
    CLUSTER = "cluster"


@dataclass(frozen=True, slots=True)
class SecretIds:
    host: str = ""
    cluster: str = ""

    def on(self, store: SecretStore) -> str:
        return self.host if store is SecretStore.HOST else self.cluster


#: Every deployed role that mounts the secrets directory; a run pod mounts none.
EVERY_MOUNTING_ROLE = frozenset({Role.INIT, Role.ADMIN, Role.WORKER, Role.FORGE_WRITER, Role.SLACK_LISTENER, Role.MCP})


class AdminRole(StrEnum):
    DEVOPS = "devops"
    ADMIN = "admin"
    FACTORY = "factory"


class Scope(StrEnum):
    EVERY_VENUE = "every-venue"
    DEPLOYED_VENUE = "deployed-venue"
    WORKSTATION = "workstation"
    PER_ADMIN = "per-admin"


class Lifetime(StrEnum):
    PERMANENT = "permanent"
    TEMPORARY = "temporary"


class RemovalCondition(StrEnum):
    PER_ADMIN_GITLAB_CONTAINERS = "the forge writer reads one container per admin"
    REFERENCES_READ = "the venue reads Secret Manager references, so no stored copy is left"


_PLACEHOLDER = re.compile(r"<[^>]+>")


@dataclass(frozen=True, slots=True)
class SecretLabel:
    label: str
    ids: SecretIds
    store: Store
    purpose: str
    admin_role: AdminRole
    readers: frozenset[Role]
    scope: Scope
    lifetime: Lifetime = Lifetime.PERMANENT
    replaced_by: str = ""
    removal_condition: RemovalCondition | None = None
    deployed_label: str = ""
    #: An instance may run without it: an absent file reads as absent and is not reported as unread.
    optional: bool = False
    #: The dashboard's own set-up may store it, through the secret writer, over the value the instance put in by hand.
    set_up: bool = False

    @property
    def consumer(self) -> str:
        """Who reads it, for the secret table and the audit: rendered from :attr:`readers`, never written by hand."""
        if self.readers == EVERY_MOUNTING_ROLE:
            return "every role that mounts secrets, from its mounted file"
        if not self.readers:
            return "no deployed role: a workstation entry, or a secret read by its own id"
        where = "from the mounted file" if self.ids.cluster else "by its own id"
        return f"the {', '.join(sorted(self.readers))} role(s), {where}"

    def name_on(self, store: SecretStore) -> str:
        return self.deployed_label if store is SecretStore.CLUSTER and self.deployed_label else self.label

    @property
    def names(self) -> tuple[str, ...]:
        return (self.label, self.deployed_label) if self.deployed_label else (self.label,)

    @property
    def is_pattern(self) -> bool:
        return bool(_PLACEHOLDER.search(self.label))

    def covers(self, name: str) -> bool:
        return self.placeholders(name) is not None

    def instance(self, *values: str) -> str:
        filled = iter(values)
        return _PLACEHOLDER.sub(lambda _found: next(filled), self.label)

    @property
    def user_kind(self) -> str | None:
        """The kind of user secret this label names one person's of; ``None`` for a factory secret."""
        return next((kind for kind in STORED_KINDS if self.ids.cluster == user_pattern(kind)), None)

    def person(self, name: str) -> tuple[str, str, str | None] | None:
        """The kind, handle and label of a person's own entry *name*, read from its first placeholder."""
        kind = self.user_kind
        if kind is None:
            return None
        account, *_ = self.placeholders(name) or ("",)
        handle, _, label = account.partition(LABEL_SEPARATOR) if kind in LABELLED_KINDS else (account, "", "")
        return kind, handle, label or None

    def placeholders(self, name: str) -> tuple[str, ...] | None:
        if not self.is_pattern:
            return () if name in self.names else None
        fixed = _PLACEHOLDER.split(self.label)
        found = re.fullmatch("(.+?)".join(re.escape(part) for part in fixed), name)
        return None if found is None else found.groups()
