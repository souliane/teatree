"""The one inventory of instance-scope Anthropic credentials the worker could read.

Every probe of "is an instance AI credential available" — the health signal, the post-migrate
gate behind ``t3 <overlay> credentials check`` — asks this module, which asks the same
:class:`~teatree.credential_config.PassPathSelector` the worker routes through plus the
environment variables the credential classes themselves read. Entry names and states only, never values.
"""

import datetime as dt
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256

from django.db.models import QuerySet
from django.utils import timezone

from teatree.core.models import AnthropicTokenUsage, FactoryFigures, TaskAttempt, UsageWindowState
from teatree.credential_config import ENV_OAUTH_ACCOUNT, LIST_SETTING, PassPathSelector, TokenKind
from teatree.credential_health import describe_set_aside, known_exhaustion
from teatree.credential_recovery import fully_held_kinds
from teatree.llm.anthropic_limits import LimitCause
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential
from teatree.paid_gate import EXHAUSTION_CAUSES
from teatree.utils.mounted_secrets import MODEL_CREDENTIAL_IDS, mount_directory
from teatree.utils.secrets import SecretStoreError, read_pass

#: A pass store spawns gpg per entry, so one process reads the inventory this often at most.
CACHE_TTL_SECONDS = 300.0

_ENV_VAR: dict[TokenKind, str] = {
    TokenKind.OAUTH: AnthropicSubscriptionCredential.spec.env_var,
    TokenKind.API_KEY: AnthropicApiKeyCredential.spec.env_var,
}


class CredentialState(StrEnum):
    OK = "ok"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class InstanceCredential:
    kind: TokenKind
    source: str
    entry: str
    state: CredentialState
    detail: str = ""

    @property
    def usable(self) -> bool:
        return self.state is CredentialState.OK

    @property
    def reading_key(self) -> str:
        if self.source == "store":
            return self.entry
        return ENV_OAUTH_ACCOUNT if self.kind is TokenKind.OAUTH else ""

    @staticmethod
    def remedy() -> str:
        """How this venue is given an instance credential: a file of its Secret where one is mounted, else an entry."""
        if mount_directory() is not None:
            login, key = (MODEL_CREDENTIAL_IDS[kind.value] for kind in (TokenKind.OAUTH, TokenKind.API_KEY))
            return f"add the subscription login as `{login}`, or an API key as `{key}`, to the instance's Secret"
        return (
            f"set {_ENV_VAR[TokenKind.OAUTH]}, or provision an entry with `t3 teatree secrets set <entry>` "
            f"and add it to {LIST_SETTING[TokenKind.OAUTH]}"
        )

    def published(self) -> dict[str, str]:
        return {"kind": self.kind.value, "source": self.source, "entry": self.entry, "state": self.state.value}

    @classmethod
    def from_publication(cls, record: dict[str, str]) -> "InstanceCredential":
        return cls(TokenKind(record["kind"]), record["source"], record["entry"], CredentialState(record["state"]))

    @classmethod
    def stored(cls, kind: TokenKind, entry: str) -> "InstanceCredential":
        try:
            state = CredentialState.OK if read_pass(entry) else CredentialState.ABSENT
        except SecretStoreError as exc:
            return cls(kind, "store", entry, CredentialState.UNREADABLE, str(exc))
        return cls(kind, "store", entry, state)


@dataclass(frozen=True, slots=True)
class CredentialIdle:
    """Every configured usable source is known spent, rather than missing, unreadable or invalid.

    This is a read-only interpretation of routing's existing account/window evidence, never a new
    selection or recovery rule. A missing reset stays unknown; other fault collectors remain independent.
    """

    resumes_at: dt.datetime | None
    outage: str

    @property
    def description(self) -> str:
        when = (
            f"The first known reset is {self.resumes_at.astimezone(dt.UTC):%Y-%m-%d %H:%M} UTC."
            if self.resumes_at is not None
            else "No recovery time is known."
        )
        return (
            "The factory is idle: every configured login and API key is spent. "
            f"{when} Work resumes automatically when a login or key can serve."
        )

    @classmethod
    def read(
        cls,
        now: dt.datetime,
        *,
        credentials: tuple[InstanceCredential, ...] | None = None,
        readings: Iterable[AnthropicTokenUsage] | None = None,
        windows: Iterable[UsageWindowState] | None = None,
    ) -> "CredentialIdle | None":
        readings = instance_readings() if readings is None else readings
        rows = {row.pass_path: row for row in readings if row.is_ruled_out(now)}
        active = {
            window.lane: window
            for window in (UsageWindowState.objects.active() if windows is None else windows)
            if not window.should_clear(now)
        }
        if not any(known_exhaustion(row) for row in rows.values()) and not any(
            window.cause in EXHAUSTION_CAUSES
            or (window.lane == TaskAttempt.Lane.METERED and window.cause == LimitCause.API_CREDIT.value)
            for window in active.values()
        ):
            return None
        found = instance_ai_credentials() if credentials is None else credentials
        if not found or any(not credential.usable for credential in found):
            return None
        return cls._from_sources(now, found, rows, active)

    @classmethod
    def _from_sources(
        cls,
        now: dt.datetime,
        found: tuple[InstanceCredential, ...],
        rows: dict[str, AnthropicTokenUsage],
        active: dict[str, UsageWindowState],
    ) -> "CredentialIdle | None":
        """Every configured source must carry known exhaustion in the same supplied snapshot."""
        resets: list[dt.datetime] = []
        markers: list[str] = []
        for credential in effective_instance_credentials(found):
            account = credential.reading_key
            row = rows.get(account)
            if row is not None and row.is_ruled_out(now):
                if not known_exhaustion(row):
                    return None
                if row.frees_up_at is not None:
                    resets.append(row.frees_up_at)
                markers.append(f"{account}:{row.exhausted_since or row.checked_at}")
                continue
            if credential.source != "env":
                return None
            lane = TaskAttempt.Lane.SUBSCRIPTION if credential.kind is TokenKind.OAUTH else TaskAttempt.Lane.METERED
            window = active.get(lane)
            causes = EXHAUSTION_CAUSES if credential.kind is TokenKind.OAUTH else {LimitCause.API_CREDIT.value}
            if window is None or window.cause not in causes:
                return None
            if window.resets_at is not None:
                resets.append(window.resets_at)
            markers.append(f"window-{window.pk}")
        outage = sha256("\n".join(sorted(markers)).encode()).hexdigest()[:24]
        return cls(min(resets, default=None), outage)


@dataclass(slots=True)
class _Memo:
    taken_at: float | None = None
    credentials: tuple[InstanceCredential, ...] = ()

    def holds_fresh(self) -> bool:
        return self.taken_at is not None and time.monotonic() - self.taken_at < CACHE_TTL_SECONDS


_memo = _Memo()


def reset_instance_credential_cache() -> None:
    _memo.taken_at = None
    _memo.credentials = ()


def _take() -> tuple[InstanceCredential, ...]:
    found: list[InstanceCredential] = []
    for kind in TokenKind:
        if os.environ.get(_ENV_VAR[kind], "").strip():
            found.append(InstanceCredential(kind, "env", _ENV_VAR[kind], CredentialState.OK))
        found.extend(InstanceCredential.stored(kind, entry) for entry in PassPathSelector.all_configured_paths(kind))
    return tuple(found)


def instance_ai_credentials(*, fresh: bool = False) -> tuple[InstanceCredential, ...]:
    if fresh or not _memo.holds_fresh():
        _memo.credentials = _take()
        _memo.taken_at = time.monotonic()
    return _memo.credentials


def effective_instance_credentials(credentials: tuple[InstanceCredential, ...]) -> tuple[InstanceCredential, ...]:
    if any(item.source == "store" and item.kind is TokenKind.API_KEY for item in credentials):
        return tuple(item for item in credentials if item.source != "env" or item.kind is not TokenKind.API_KEY)
    return credentials


def instance_readings(
    *, kind: TokenKind | None = None, credentials: tuple[InstanceCredential, ...] | None = None
) -> QuerySet[AnthropicTokenUsage]:
    """Usage of credentials currently available to instance selection, including its environment login."""
    kinds = tuple(TokenKind) if kind is None else (kind,)
    paths = (
        {path for selected in kinds for path in PassPathSelector.current_members(selected)}
        if credentials is None
        else {item.reading_key for item in credentials if item.kind in kinds and item.reading_key}
    )
    return AnthropicTokenUsage.objects.filter(pass_path__in=paths)


def instance_subscription_readings(
    *, credentials: tuple[InstanceCredential, ...] | None = None
) -> QuerySet[AnthropicTokenUsage]:
    return instance_readings(kind=TokenKind.OAUTH, credentials=credentials)


def instance_metered_readings(
    *, credentials: tuple[InstanceCredential, ...] | None = None
) -> QuerySet[AnthropicTokenUsage]:
    return instance_readings(kind=TokenKind.API_KEY, credentials=credentials)


def publishable_instance_credentials() -> list[dict[str, str]] | None:
    try:
        return [item.published() for item in _take()]
    except SecretStoreError:
        return None


def published_instance_credentials() -> tuple[InstanceCredential, ...]:
    row = FactoryFigures.objects.newest()
    if (
        row is None
        or row.instance_credentials is None
        or timezone.now() - row.published_at > dt.timedelta(seconds=CACHE_TTL_SECONDS)
    ):
        message = "the worker's instance credential inventory is unavailable"
        raise SecretStoreError(message)
    return tuple(InstanceCredential.from_publication(item) for item in row.instance_credentials)


def fully_held_pools(now: dt.datetime) -> dict[TokenKind, list[str]]:
    """Each credential kind whose every pool account is set aside with no reset, with each account's reason."""
    return {kind: describe_set_aside(PassPathSelector.pool(kind), now) for kind in fully_held_kinds(now)}
