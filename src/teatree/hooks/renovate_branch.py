"""Renovate's branch namespace and author logins, judged without Django so a push hook can ask too."""

import re
from collections.abc import Iterable
from typing import Final

RENOVATE_BRANCH_PREFIX: Final = "renovate/"
RENOVATE_LOGINS_SETTING: Final = "renovate_author_logins"
_ACCESS_TOKEN_BOT: Final = re.compile(r"^(?:project|group)_\d+_bot(?:_|$)")


def is_renovate_author_on_its_branch(login: str, branch: str, configured: Iterable[str], *, declared_bot: bool) -> bool:
    """An exactly listed login the forge calls a bot, or a project or group token bot, on Renovate's branch."""
    folded = login.strip().casefold()
    listed = {entry.strip().casefold() for entry in configured if entry.strip()}
    bot = declared_bot or bool(_ACCESS_TOKEN_BOT.match(folded))
    return branch.startswith(RENOVATE_BRANCH_PREFIX) and bool(folded) and folded in listed and bot
