"""The forge writer mints the GitHub App's read tokens and keeps the worker's token file fresh before they end."""

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from teatree.backends.github.app_auth import TOKEN_REFRESH_MARGIN, TOKENS, InstallationTokens, TokenRequest
from teatree.backends.github.read_token import READ_PERMISSIONS, PublishedToken, publish, token_file
from teatree.core.models import GitHubAppInstallation
from teatree.secret_store.secret_registry import GITHUB_APP_KEY
from teatree.utils.mounted_secrets import mounted_payload

logger = logging.getLogger(__name__)

RETRY_SECONDS: Final = 60.0
IDLE_SECONDS: Final = 600.0


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class ReadTokenPublisher:
    tokens: InstallationTokens = TOKENS
    clock: Callable[[], datetime] = _utcnow
    _started: bool = field(default=False, init=False)

    def publish(self) -> datetime | None:
        """Mint one read token per installation over its confirmed repositories; the time to publish again, if any."""
        path = token_file()
        private_key = mounted_payload(GITHUB_APP_KEY.ids.cluster)
        if path is None or not private_key:
            return None
        published: list[PublishedToken] = []
        for installation, repository_ids in self._confirmed():
            request = TokenRequest(installation.installation_id, READ_PERMISSIONS, repository_ids=repository_ids)
            minted = self.tokens.token(installation.app_id, private_key, request)
            owner = installation.account_login.casefold()
            published.append(PublishedToken(owner, minted.token, minted.expires_at, minted.permissions))
        publish(published, path)
        if not published:
            return None
        return min(token.expires_at for token in published) - TOKEN_REFRESH_MARGIN

    @staticmethod
    def _confirmed() -> list[tuple[GitHubAppInstallation, tuple[int, ...]]]:
        installations = GitHubAppInstallation.objects.filter(suspended_at__isnull=True).order_by("installation_id")
        found = [(installation, tuple(installation.active_repo_ids)) for installation in installations]
        return [(installation, ids) for installation, ids in found if ids]

    def run_forever(self, sleep: Callable[[float], None] = time.sleep) -> None:
        while True:
            try:
                due = self.publish()
            except Exception:
                logger.warning("the GitHub read tokens could not be published", exc_info=True)
                sleep(RETRY_SECONDS)
                continue
            wait = IDLE_SECONDS if due is None else (due - self.clock()).total_seconds()
            sleep(max(RETRY_SECONDS, wait))

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self.run_forever, name="github-read-tokens", daemon=True).start()


PUBLISHER: Final = ReadTokenPublisher()
