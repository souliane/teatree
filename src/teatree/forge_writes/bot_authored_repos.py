from collections.abc import Collection
from enum import StrEnum

from teatree.config.repos_row import RepoAction, allows, projects_allowing, readable_declared_row


def bot_authored_slugs(*, forge: str = "gitlab") -> frozenset[str]:
    """The repositories the instance grants ``write_as_bot``: exact slugs, never a prefix, read on every call.

    A store that could not be read raises instead of answering "none".
    """
    return projects_allowing(RepoAction.WRITE_AS_BOT, forge=forge, row=readable_declared_row())


def is_bot_authored(project_path: str, *, forge: str = "gitlab") -> bool:
    """Whether the instance grants *project_path* ``write_as_bot``; a store that could not be read raises."""
    return allows(project_path, RepoAction.WRITE_AS_BOT, forge=forge, row=readable_declared_row())


class Authorship(StrEnum):
    FACTORY_AUTHORED = "factory_authored"
    HUMAN_AUTHORED = "human_authored"


def factory_repo_authorship(
    project_path: str, author: str, factory_logins: Collection[str], *, forge: str = "gitlab"
) -> Authorship | None:
    if not allows(project_path, RepoAction.WRITE_AS_BOT, forge=forge):
        return None
    declared = {login.casefold() for login in factory_logins}
    ours = bool(author) and author.casefold() in declared
    return Authorship.FACTORY_AUTHORED if ours else Authorship.HUMAN_AUTHORED
