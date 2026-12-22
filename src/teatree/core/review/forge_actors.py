"""One forge-login classification shared by note and review consumers."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from teatree.config import get_effective_settings
from teatree.core import self_forge_identities
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.forge_payload import source_branch_of
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.hooks.renovate_branch import is_renovate_author_on_its_branch
from teatree.types import RawAPIDict

_ACCESS_TOKEN_BOT = re.compile(r"(?:^|_)bot(?:_|$)")


@dataclass(frozen=True, slots=True)
class ForgeActors:
    system_logins: frozenset[str] = frozenset()

    @classmethod
    def for_url(cls, url: str) -> "ForgeActors":
        return cls(frozenset(login.strip().casefold() for login in declared_identities_for_url(url) if login.strip()))

    def is_automation(self, login: str, *, user_type: str = "", system: bool = False) -> bool:
        normalized = login.strip().casefold()
        return (
            system
            or not normalized
            or normalized in self.system_logins
            or user_type.casefold() == "bot"
            or normalized.endswith("[bot]")
            or bool(_ACCESS_TOKEN_BOT.search(normalized))
        )


def forge_user_type(payload: RawAPIDict) -> str:
    """The account type the ``author`` or ``user`` node declares: GitLab ``bot``, GitHub ``type``."""
    person = payload.get("author") or payload.get("user")
    if not isinstance(person, dict):
        return ""
    if person.get("bot") is True:
        return "Bot"
    return str(person.get("type") or person.get("user_type") or "")


def is_listed_renovate_login(login: str) -> bool:
    """Whether *login* is one of the configured Renovate author logins, compared case-folded."""
    return login.strip().casefold() in {
        name.strip().casefold() for name in get_effective_settings().renovate_author_logins
    }


def is_renovate_mr(pr: RawAPIDict) -> bool:
    """A listed Renovate login the forge declares a bot, on Renovate's own branch namespace."""
    branch = source_branch_of(pr)
    author = pr.get("author")
    login = str(author.get("username") or author.get("login") or "").casefold() if isinstance(author, dict) else ""
    if not login:
        return False
    url = pr.get("web_url") or pr.get("html_url")
    ours = ForgeActors.for_url(url if isinstance(url, str) else "").system_logins
    configured = get_effective_settings().renovate_author_logins
    declared_bot = forge_user_type(pr) == "Bot"
    return login not in ours and is_renovate_author_on_its_branch(login, branch, configured, declared_bot=declared_bot)


def is_pin_or_release_mr(pr: RawAPIDict) -> bool:
    """A source branch under one of the ``pin_release_branch_prefixes``: a branch class the factory is told to skip."""
    prefixes = tuple(prefix for prefix in get_effective_settings().pin_release_branch_prefixes if prefix.strip())
    return source_branch_of(pr).startswith(prefixes)


def resolve_identities(
    host: CodeHostBackend, identities: Sequence[str], *, login: str | None = None
) -> tuple[str, ...]:
    """The forge handles a scan queries: the configured aliases verbatim, else the host's current user.

    Explicit aliases win so a misconfigured ``current_user`` (wrong PAT scope, or a token whose
    ``/user`` differs from the human's preferred handle) cannot silently collapse the query.
    """
    if identities:
        return tuple(dict.fromkeys(identities))
    user = host.current_user() if login is None else login
    return (user,) if user else ()


def resolve_pr_authors(
    host: CodeHostBackend, identities: Sequence[str], *, origin: str, login: str | None = None
) -> tuple[str, ...]:
    """Whose open merge requests are ours: the owner's handles plus the bots declared ours on *origin*'s host."""
    declared = self_forge_identities.declared_identities_for_url(origin)
    token_login = self_forge_identities.MergeRequestAuthor.our_login(host, origin) if login is None else login
    return tuple(dict.fromkeys(name for name in (*identities, token_login, *declared) if name))
