"""Which forge answers the identity questions about a token: one table, so the ladder asks every forge alike.

Each entry is the forge's module itself, so a call reads the function the module holds when it runs.
"""

from types import ModuleType
from typing import Final, Protocol, cast

from teatree.forge_identity import introspect as gitlab
from teatree.forge_identity import introspect_github as github
from teatree.forge_identity.introspect import TokenFacts


class Introspection(Protocol):
    FORGE_NAME: str

    def project_visible(self, path: str, token: str, /) -> bool: ...

    def signed_in_user(self, token: str, /) -> tuple[int, str]: ...

    def access_level(self, path: str, token: str, user_id: int, /) -> int: ...

    def token_facts(self, token: str, /) -> TokenFacts: ...

    def token_class_refusal(self, facts: TokenFacts, *, account: str, reading: bool) -> str: ...


BY_FORGE: Final[dict[str, ModuleType]] = {"gitlab": gitlab, "github": github}


def introspection_for(forge: str) -> Introspection:
    return cast("Introspection", BY_FORGE[forge])
