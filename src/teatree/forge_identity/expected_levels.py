from collections.abc import Mapping

from teatree.forge_writer.rules.ruled import ruled_ci_files
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs

DEVELOPER = 30


def expected_bot_levels() -> Mapping[str, int]:
    """The level the bot holds on each ruled and bot-authored repository; every other project has no expected level."""
    return dict.fromkeys(frozenset(ruled_ci_files()) | bot_authored_slugs(), DEVELOPER)
