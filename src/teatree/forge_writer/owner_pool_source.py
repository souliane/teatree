"""Where the writer reads its owner pool: its Secret Manager entry, mounted as a file."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self

from teatree.forge_writer.secret_fetch import GCP_ENTRY, SecretAnswer, fetch_secret
from teatree.forge_writer.secret_names import DEFAULT_OWNER_POOL_NAME, OWNER_POOL_NAME_SETTING
from teatree.forge_writer.user_fallback import UserFallbackStore


def fetch_owner_pool_secret() -> str:
    return fetch_secret(os.environ.get(OWNER_POOL_NAME_SETTING) or DEFAULT_OWNER_POOL_NAME)


@dataclass(frozen=True, slots=True)
class OwnerPoolSource:
    secret: Callable[[], str] = fetch_owner_pool_secret

    @classmethod
    def for_venue(cls) -> Self:
        return cls()

    def read(self) -> SecretAnswer:
        return SecretAnswer(self.secret(), GCP_ENTRY)


def owner_pool_store(source: OwnerPoolSource) -> UserFallbackStore:
    return UserFallbackStore(fetch=source.read, admits=None, noun="owner pool")
