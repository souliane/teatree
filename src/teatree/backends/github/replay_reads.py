"""The reads a GitHub poll makes, with the bot's token or the App's published read token, never a person's pick."""

from dataclasses import dataclass, field

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.read_token import app_read_token
from teatree.types import RawAPIDict


@dataclass(frozen=True, slots=True)
class GitHubReplayReads:
    token: str = field(repr=False)

    def get_json(self, endpoint: str) -> object:
        return api_get(endpoint, token=self.token)

    def get_json_paginated(self, endpoint: str, *, items_key: str = "") -> list[RawAPIDict]:
        return api_get_paginated(endpoint, token=self.token, strict=True, items_key=items_key)


def read_token(slug: str, *, bot_token: str) -> str:
    """The bot's token, else the App's published read token for *slug*'s owner; ``""`` when neither is there.

    A person's own login is never asked here: each pick records a grant, and these reads run on every tick.
    """
    return bot_token or app_read_token(slug)


def replay_reads(slug: str, *, bot_token: str) -> GitHubReplayReads | None:
    token = read_token(slug, bot_token=bot_token)
    return GitHubReplayReads(token) if token else None
