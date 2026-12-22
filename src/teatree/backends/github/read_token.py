"""The one file the forge writer hands the worker its GitHub App read tokens through: read permissions only."""

import json
import logging
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from teatree.backends.github.app_auth import TOKEN_REFRESH_MARGIN, AppAuthError
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

READ_TOKEN_FILE_SETTING: Final = "FACTORY_GITHUB_READ_TOKEN_FILE"  # noqa: S105 — the setting's NAME, not a token
#: What a published token may do: read the code, the items and the checks of the confirmed repositories, nothing more.
READ_PERMISSIONS: Final = (
    ("checks", "read"),
    ("contents", "read"),
    ("issues", "read"),
    ("metadata", "read"),
    ("pull_requests", "read"),
    ("statuses", "read"),
)
_FILE_MODE: Final = 0o640


def reads_only(permissions: dict[str, str]) -> bool:
    return bool(permissions) and all(level == "read" for level in permissions.values())


@dataclass(frozen=True, slots=True)
class PublishedToken:
    owner: str
    token: str = field(repr=False)
    expires_at: datetime
    permissions: dict[str, str] = field(default_factory=dict)

    def as_entry(self) -> RawAPIDict:
        return {
            "owner": self.owner,
            "token": self.token,
            "expires_at": self.expires_at.isoformat(),
            "permissions": self.permissions,
        }


def token_file() -> Path | None:
    configured = os.environ.get(READ_TOKEN_FILE_SETTING, "").strip()
    return Path(configured) if configured else None


def publish(tokens: Sequence[PublishedToken], path: Path) -> None:
    """Replace the file with *tokens* at once; a token that may do more than read is refused and nothing is written."""
    if wider := [token.owner for token in tokens if not reads_only(token.permissions)]:
        msg = f"GitHub App read token: refusing to publish a token that may do more than read ({', '.join(wider)})"
        raise AppAuthError(msg)
    text = json.dumps({"tokens": [token.as_entry() for token in tokens]})
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".read-token-")
    try:
        os.fchmod(handle, _FILE_MODE)
        with os.fdopen(handle, "w", encoding="utf-8") as written:
            written.write(text)
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _entry(raw: object) -> PublishedToken | None:
    if not isinstance(raw, dict):
        return None
    owner, token, expires, permissions = (raw.get(key) for key in ("owner", "token", "expires_at", "permissions"))
    if not (isinstance(owner, str) and isinstance(token, str) and token and isinstance(expires, str)):
        return None
    if not isinstance(permissions, dict):
        return None
    granted = {str(key): str(value) for key, value in permissions.items()}
    return PublishedToken(owner.casefold(), token, datetime.fromisoformat(expires), granted)


def read_token_for(owner: str, *, now: datetime) -> PublishedToken | None:
    """The fresh read token the writer published for *owner*'s installation; ``None`` when there is none to use."""
    path = token_file()
    if path is None or not owner:
        return None
    try:
        entries = json.loads(path.read_text(encoding="utf-8")).get("tokens")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        logger.warning("the GitHub read token file %s cannot be read", path, exc_info=True)
        return None
    for raw in entries if isinstance(entries, list) else []:
        entry = _entry(raw)
        if (
            entry is not None
            and entry.owner == owner.casefold()
            and reads_only(entry.permissions)
            and entry.expires_at - TOKEN_REFRESH_MARGIN > now
        ):
            return entry
    return None


def app_read_token(repo: str) -> str:
    """The fresh read token published now for *repo*'s owner (``owner/name``); ``""`` when there is none to use."""
    published = read_token_for(repo.partition("/")[0], now=datetime.now(UTC))
    return published.token if published is not None else ""
