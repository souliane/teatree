"""Which merge requests the owner-merge loop works on: the declared owner-merge repositories and the factory's own."""

from collections.abc import Collection

from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.seam_default.repos import declared_repos

#: The site every repository the owner-merge loop works on lives on.
OWNER_MERGE_SITE = "https://gitlab.com/"


def _prefixes(projects: Collection[str]) -> tuple[str, ...]:
    return tuple(f"{OWNER_MERGE_SITE}{project}/" for project in projects)


def owner_merge_projects() -> tuple[str, ...]:
    return declared_repos().owner_merge_project_paths


def owner_merge_prefixes() -> tuple[str, ...]:
    return _prefixes(owner_merge_projects())


def bot_listed_prefixes() -> tuple[str, ...]:
    """The bot's merge requests are also listed in the merge-train repositories, so each is refused in words."""
    return (*owner_merge_prefixes(), *_prefixes(declared_repos().merge_train_project_paths))


def factory_prefixes() -> tuple[str, ...]:
    return _prefixes(sorted(bot_authored_slugs()))
