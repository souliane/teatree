from collections.abc import Iterable
from dataclasses import dataclass

from teatree.backends.gitlab.forge_users import is_bot_account, username
from teatree.core.self_forge_identities import declared_identities_for_url


@dataclass(frozen=True, slots=True)
class ForgeActors:
    """Who a forge login is: one of ours, a colleague, or automation that must never start content work."""

    selves: frozenset[str]
    factory: frozenset[str] = frozenset()

    @classmethod
    def of(cls, selves: Iterable[str]) -> "ForgeActors":
        return cls(selves=frozenset(login.casefold() for login in selves))

    @classmethod
    def for_url(cls, url: str, *, owners: Iterable[str] = ()) -> "ForgeActors":
        factory = frozenset(login.casefold() for login in declared_identities_for_url(url))
        return cls(selves=frozenset(login.casefold() for login in owners) | factory, factory=factory)

    def is_self(self, user: object) -> bool:
        return username(user).casefold() in self.selves

    def is_automation(self, user: object) -> bool:
        login = username(user).casefold()
        return not login or login in self.factory or is_bot_account(user)

    def colleague_login(self, user: object) -> str:
        login = username(user)
        return login if login and not self.is_self(user) and not is_bot_account(user) else ""
