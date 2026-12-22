"""Who GitHub shows a repository to: whether it is private, whether a person owns it, and its collaborators.

GitHub shows a private repository a person owns to that person and its collaborators only; an organization's repository
reaches members beyond the list, so it is never read as seen by its collaborators alone.
"""

from dataclasses import dataclass
from typing import Self

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.core.intake.forge_payload import login_of
from teatree.types import RawAPIDict


@dataclass(frozen=True, slots=True)
class RepositoryAudience:
    private: bool
    owned_by_a_person: bool
    collaborators: frozenset[str]

    @classmethod
    def read(cls, slug: str, *, token: str) -> Self:
        repository = api_get(f"repos/{slug}", token=token)
        if not isinstance(repository, dict) or not isinstance(owner := repository.get("owner"), dict):
            msg = f"the repository {slug} could not be read"
            raise TypeError(msg)
        listed = api_get_paginated(f"repos/{slug}/collaborators?affiliation=all&per_page=100", token=token, strict=True)
        return cls(repository.get("private") is True, owner.get("type") == "User", _logins(listed))

    def shown_beyond(self, login: str) -> str:
        """Who else than *login*, a case-folded account, may see the repository; empty when nobody."""
        if not self.private:
            return "it is not private"
        if not self.owned_by_a_person:
            return "an organization owns it"
        if others := sorted(self.collaborators - {login}):
            return f"{', '.join(others)} can see it"
        return "" if self.collaborators else "no collaborator was read"


def _logins(collaborators: list[RawAPIDict]) -> frozenset[str]:
    logins = [login_of(collaborator).casefold() for collaborator in collaborators]
    if not all(logins):
        msg = "a collaborator of the repository names no login"
        raise TypeError(msg)
    return frozenset(logins)
