"""Where the secret writer stores a person's secret: the one choice of its store, by ``FACTORY_SECRET_WRITER_BACKEND``.

The default is the cluster the writer runs in; Google Secret Manager is the explicit alternative and needs the
Secret Manager project the venue names (``teatree.secret_store.factory_secrets``).
"""

import os
from collections.abc import Mapping
from enum import StrEnum
from typing import Protocol

from teatree.secret_store.factory_secrets import secret_project
from teatree.secret_writer.kubernetes_store import KubernetesSecretStore
from teatree.secret_writer.store import SecretManagerStore

BACKEND_SETTING = "FACTORY_SECRET_WRITER_BACKEND"
GOOGLE_WRITER_ACCOUNT_NAME = "factory-secret-writer"


class SecretStore(Protocol):
    def add(self, secret_id: str, value: str) -> str: ...

    def check(self, secret_id: str) -> None:
        """Refuse what :meth:`add` would refuse now; nothing is stored."""


class Backend(StrEnum):
    KUBERNETES = "kubernetes"
    GOOGLE = "google"

    @classmethod
    def configured(cls, env: Mapping[str, str] | None = None) -> "Backend":
        name = (os.environ if env is None else env).get(BACKEND_SETTING, "").strip() or cls.KUBERNETES
        try:
            return cls(name)
        except ValueError:
            message = f"{BACKEND_SETTING}={name!r} is not a store the secret writer knows: {', '.join(cls)}"
            raise ValueError(message) from None

    def store(self, *, google_account: str = "") -> SecretStore:
        if self is Backend.KUBERNETES:
            return KubernetesSecretStore()
        return SecretManagerStore.impersonating(google_account or google_writer_account())


def google_writer_account() -> str:
    if not (project := secret_project()):
        message = "the Google store needs the Secret Manager project this venue names, and it names none"
        raise ValueError(message)
    return f"{GOOGLE_WRITER_ACCOUNT_NAME}@{project}.iam.gserviceaccount.com"
