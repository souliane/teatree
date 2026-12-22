"""The writer's own Slack line per landed, refused or abandoned write: one the model's shell cannot withhold."""

import logging
import os
import threading
import time
from collections.abc import Callable

import httpx

from teatree.backends.slack.endpoint import SLACK_API_URL, bearer_headers
from teatree.core.backend_registry import slack_owner_dm_only_pinned
from teatree.forge_writer.ledger import Entry, Ledger
from teatree.forge_writer.secret_fetch import SecretUnreadableError, fetch_secret
from teatree.forge_writer.secret_names import SLACK_BOT_NAME
from teatree.forge_writes.log_text import WriteLine, forge_write_line
from teatree.utils.command_redaction import scrub
from teatree.utils.credential_scrub import credential_kind

logger = logging.getLogger(__name__)

_POST_URL = f"{SLACK_API_URL}/chat.postMessage"
_POST_TIMEOUT_SECONDS = 3.0
_TOKEN_TTL_SECONDS = 600.0
_DRAIN_LIMIT = 10
_DRAIN_BUDGET_SECONDS = 8.0
_SECRET_TIMEOUT_SECONDS = 10.0
_DEAD_TOKEN_ERRORS = frozenset({"invalid_auth", "not_authed", "token_revoked", "account_inactive"})
#: The writer's own environment names its log channel, so no setting the worker can write redirects the line.
LOG_CHANNEL_SETTING = "FACTORY_FORGE_WRITER_LOG_CHANNEL_ID"


def log_channel() -> str:
    """The channel the writer posts its line per write to; unset posts none."""
    return os.environ.get(LOG_CHANNEL_SETTING, "").strip()


def fetch_slack_token() -> str:
    return fetch_secret(SLACK_BOT_NAME, timeout=_SECRET_TIMEOUT_SECONDS)


def line_of(entry: Entry) -> str:
    return scrub(
        forge_write_line(
            WriteLine(
                kind=entry.kind,
                project=entry.project,
                account=entry.written_as,
                url=entry.url,
                run_id=entry.run_id,
                status=entry.status,
                reason=entry.reason,
            )
        )
    )


class SlackLog:
    def __init__(
        self,
        ledger: Ledger,
        *,
        fetch: Callable[[], str] = fetch_slack_token,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.problem = ""
        self._ledger = ledger
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._secret = ""
        self._fetched_at: float | None = None

    def announce(self) -> None:
        started = self._clock()
        try:
            for entry in self._ledger.unlogged(_DRAIN_LIMIT):
                if self._clock() - started >= _DRAIN_BUDGET_SECONDS or not self._deliver(entry):
                    return
        except Exception:
            logger.warning("the writer's Slack line failed; what it owes stays in the ledger", exc_info=True)

    def _deliver(self, entry: Entry) -> bool:
        if not self._ledger.claim_log(entry.id):
            return True
        line = line_of(entry)
        if kind := credential_kind(line):
            self.problem = f"the line for write {entry.id} carries {kind}; it is closed out unposted"
            return True
        posted = False
        try:
            posted = self._post(line)
        finally:
            if not posted:
                self._ledger.release_log(entry.id)
        return posted

    def _post(self, text: str) -> bool:
        # Its destination is a shipped log channel, never the owner's DM, so under the pin it posts nowhere.
        if not (channel := log_channel()) or slack_owner_dm_only_pinned():
            return False
        secret = self._secret_now()
        if not secret:
            return False
        try:
            response = httpx.post(
                _POST_URL,
                headers=bearer_headers(secret),
                json={"channel": channel, "text": text},
                timeout=_POST_TIMEOUT_SECONDS,
            )
            answer = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.problem = f"Slack could not be reached or understood ({type(exc).__name__})"
            return False
        if isinstance(answer, dict) and answer.get("ok") is True and answer.get("ts"):
            self.problem = ""
            return True
        error = str(answer.get("error")) if isinstance(answer, dict) else "an answer that is not an object"
        if error in _DEAD_TOKEN_ERRORS:
            self._fetched_at = None
        self.problem = f"Slack refused the line ({error})"
        return False

    def _secret_now(self) -> str:
        with self._lock:
            now = self._clock()
            if self._fetched_at is None or now - self._fetched_at >= _TOKEN_TTL_SECONDS:
                self._fetched_at = now
                try:
                    self._secret = self._fetch().strip()
                except SecretUnreadableError as exc:
                    self._secret = ""
                    self.problem = f"the Slack secret cannot be read: {exc}"
                else:
                    self.problem = "" if self._secret else "the Slack secret is empty"
            return self._secret
