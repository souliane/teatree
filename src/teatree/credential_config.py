r"""Config-aware, per-account routing factory for the Anthropic credentials.

The domain-layer bridge between the foundation-pure credential mechanics
(``teatree.llm.credentials``), the rate-limit reader (``teatree.llm.rate_limits``),
the DB-backed config store (``ConfigSetting``) and the routing state
(``AnthropicTokenUsage`` health cache + ``AnthropicActivePick`` sticky pointer). The
foundation credential module MUST NOT import the domain models, so the per-account
``pass_path`` override is SELECTED here and INJECTED into the credential as a plain
string.

Each credential *kind* (subscription OAuth / metered API key) reads an ORDERED LIST
of candidate ``pass`` entries from the config store (keys
``anthropic_oauth_pass_paths`` / ``anthropic_api_key_pass_paths``, overlay scope then
global). :class:`PassPathSelector` then routes to the first account that is not
exhausted:

*   An empty list for the REQUESTED scope falls back to the cross-scope union, so a bare
    eval shell (no active overlay → the global scope) still routes to an overlay-scoped
    account without a manual env export. Only when the union is empty (nothing configured
    in ANY scope) does the selector return ``None``. The metered API-key credential then
    resolves from ``ANTHROPIC_API_KEY`` alone; a routed pool key signs from the store alone,
    so the ambient key never shadows it. The subscription OAuth credential has NO built-in default, so
    :func:`resolve_subscription_credential` instead fails loud (unless
    ``CLAUDE_CODE_OAUTH_TOKEN`` is set in the env) — it never lands on a dead entry.
*   A subscription token set in the environment joins a non-empty OAuth pool as its first account
    (:data:`ENV_OAUTH_ACCOUNT`), so it is ranked, recorded spent and skipped like a stored one.
*   Every selection ranks the fresh, measured, non-exhausted candidates
    (:func:`teatree.account_headroom.choose`: weekly headroom per share of the week left, strained accounts last)
    and keeps the sticky pick unless another is ahead of it by the switch margin — the hot path reads the CACHED
    table only, never the network, and a healthy pick keeps its warm prompt-cache prefix.
*   A pick moves only to an account carrying its own fresh measured row, so an account at 87 % of its weekly window
    no longer holds its pick while an idle one sits unused. An account of another scope serves only while none of
    the requested scope's own accounts is usable, and the pick returns to an own account as soon as one is.
*   A dispatch refreshes missing or expired OAuth readings before selecting an account.
    A failed probe leaves the candidate offered; a cold table never halts dispatch.
    Direct selector calls remain cache-only.
*   When the overlay's own accounts are all exhausted the selector falls back to ANY
    other configured account (across overlays); when every account's CACHED verdict still
    reads FRESHLY exhausted it raises :class:`AllTokensExhaustedError` (a
    :class:`CredentialError`) naming the earliest reset, halting agent work loudly.

The token that signs a probe is never logged or returned; only its ``pass_path`` and
parsed health are persisted.
"""

import contextlib
import datetime as dt
import logging
import os
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import groupby
from operator import itemgetter

from django.utils import timezone

from teatree import credential_readings as _credential_readings
from teatree.account_headroom import choose, usage_note
from teatree.core.models.anthropic_active_pick import AnthropicActivePick
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage
from teatree.core.models.config_setting import GLOBAL_SCOPE, ConfigSetting
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.credential_health import SourceHealth, WindowReset, describe_set_aside, set_aside
from teatree.credential_refresh import AccountProber, refresh_oauth_readings
from teatree.llm.anthropic_limits import ALL_TOKENS_EXHAUSTED_OPENING, ALL_TOKENS_EXHAUSTED_SIGNATURE
from teatree.llm.credentials import (
    AnthropicApiKeyCredential,
    AnthropicSubscriptionCredential,
    Credential,
    CredentialError,
    CredentialSource,
    EnvSource,
    PassSource,
    RowSource,
)
from teatree.llm.rate_limits import read_rate_limits
from teatree.utils.overlay_pin import pinned_overlay_name
from teatree.utils.secrets import AccountSourceError, SecretStoreError, read_pass, sourced_accounts

logger = logging.getLogger(__name__)

reading_from = _credential_readings.reading_from


class TokenKind(StrEnum):
    """The two Anthropic credential kinds the selector routes independently."""

    OAUTH = "oauth"
    API_KEY = "api_key"


LIST_SETTING: dict[TokenKind, str] = {
    TokenKind.OAUTH: "anthropic_oauth_pass_paths",
    TokenKind.API_KEY: "anthropic_api_key_pass_paths",
}

CREDENTIAL_TYPE: dict[TokenKind, type[AnthropicSubscriptionCredential | AnthropicApiKeyCredential]] = {
    TokenKind.OAUTH: AnthropicSubscriptionCredential,
    TokenKind.API_KEY: AnthropicApiKeyCredential,
}

_OAUTH_ENV_VAR = AnthropicSubscriptionCredential.spec.env_var
#: The pool identity of the environment's subscription token; it is never a store entry.
ENV_OAUTH_ACCOUNT = f"env:{_OAUTH_ENV_VAR}"


class AllTokensExhaustedError(CredentialError):
    """Every configured account for a credential kind is exhausted.

    A :class:`CredentialError` subclass so the existing headless / eval
    ``except CredentialError`` handlers record it as a loud dispatch refusal. The
    message names the earliest known reset so the operator knows when work can resume;
    :attr:`earliest_reset` carries the same instant as a datetime so the headless
    quiesce-and-auto-resume park (multi-account #C2) can key its release on it.
    """

    def __init__(self, message: str, *, earliest_reset: dt.datetime | None = None) -> None:
        super().__init__(message)
        #: The soonest an account frees up — the MINIMUM over exhausted accounts of each
        #: account's own ``frees_up_at`` (itself the LATEST of that account's blocking-window
        #: resets, since all of them must clear before it is usable). ``None`` when no
        #: blocking window has a known reset. NOT a token; a schedule instant.
        self.earliest_reset = earliest_reset


@dataclass(frozen=True, slots=True)
class PassPathSelector:
    """Route a credential *kind* to a healthy account's ``pass`` entry.

    Selection reads only the stored health cache and sticky pointer; it never
    probes a provider while choosing a credential.
    """

    observed_at: dt.datetime | None = None

    def select(
        self,
        kind: TokenKind,
        scope: str = GLOBAL_SCOPE,
        *,
        persist_pick: bool = True,
        skipping: frozenset[str] = frozenset(),
        owner: str = "",
    ) -> str | None:
        """The ``pass_path`` override for *kind* in *scope*, or ``None`` for the built-in.

        Ranks the overlay's own fresh measured accounts and keeps a sticky pick among them unless another is
        clearly ahead of it; only while none of them is usable does it fall back across overlays, and it
        returns to an own account as soon as one is usable again, whatever the fallback's health.
        When the REQUESTED scope has no routing configured, falls back to the cross-scope
        union — a bare eval shell (no active overlay → :data:`GLOBAL_SCOPE`) still routes
        to an overlay-scoped account without a manual env export. An empty union (nothing
        configured anywhere) returns ``None`` so the caller fails loud downstream.
        Selection performs no network I/O: a candidate is ruled out only by a FRESH stored
        exhausted verdict, and the reactive writer is what keeps those rows current. Raises
        :class:`AllTokensExhaustedError` when every account reads freshly exhausted. *skipping* leaves accounts out
        of this one selection and persists no pick, so the stored pool and its pointer stay as they are.
        A named *owner* picks among that person's own accounts only, with a sticky pick of their own.
        """
        configured = self.pool(kind, scope, owner=owner)
        fell_back_across_scopes = False
        if not configured:
            configured = self.pool(kind, owner=owner)
            if not configured:
                return None
            fell_back_across_scopes = True
        now = self.observed_at or timezone.now()
        if skipping:
            persist_pick = False
            configured = [path for path in configured if path not in skipping]

        everywhere = [path for path in self.pool(kind, owner=owner) if path not in skipping]
        rows = {row.pass_path: row for row in AnthropicTokenUsage.objects.filter(pass_path__in=everywhere)}
        pick_scope = self.pick_scope(scope, owner)
        sticky = AnthropicActivePick.objects.pick_for(kind.value, pick_scope)
        held = rows.get(sticky) if sticky and sticky not in skipping else None
        current = sticky if held is not None and held.is_fresh(now) and not held.is_ruled_out(now) else None
        own_current = current if current in configured else None
        if own_current is not None and not rows[own_current].is_measured:
            return own_current

        chosen = self._best_usable(configured, rows, now, own_current)
        if chosen is None:
            chosen = self._best_usable([path for path in everywhere if path not in configured], rows, now, current)
        if chosen is None:
            raise self._all_exhausted_error(kind, owner)
        if chosen == current or not persist_pick:
            return chosen

        AnthropicActivePick.objects.set_pick(kind.value, pick_scope, chosen)
        logger.info(
            "credential routing: %s account %s picked: %s", kind.value, chosen, self._pick_note(rows.get(chosen), now)
        )
        if fell_back_across_scopes:
            # The pass_path is a store path (already persisted), never the token value.
            logger.info(
                "credential routing: no %s account configured for requested scope %r; auto-resolved cross-scope to %s",
                kind.value,
                scope,
                chosen,
            )
        return chosen

    @staticmethod
    def _pick_note(row: AnthropicTokenUsage | None, now: dt.datetime) -> str:
        if row is None or not row.is_fresh(now):
            return "no fresh reading"
        return usage_note(row.utilization_5h, row.utilization_7d, status_5h=row.status_5h)

    @staticmethod
    def _best_usable(
        candidates: list[str], rows: dict[str, AnthropicTokenUsage], now: dt.datetime, current: str | None
    ) -> str | None:
        """The candidate with the most weekly room per share of week left that the STORED health does not rule out.

        Selection reads :class:`AnthropicTokenUsage` and nothing else, so picking an account cannot be stalled by a
        slow, throttled or unreachable rate-limit API.

        An account with no row, or one whose row has gone stale, is OFFERED rather than skipped: a cold or lagging
        table must never be able to halt dispatch. A genuinely spent account costs one refused call and then records
        itself through :func:`record_reactive_exhaustion_and_reselect`, so the mistake is self-correcting and
        bounded. Only a FRESH exhausted verdict rules a candidate out.

        Among the offered candidates, the ones we have actually MEASURED (``is_measured``: a window nobody could read
        would fabricate full headroom) are ranked by :func:`teatree.account_headroom.choose`, which keeps *current*
        unless another is clearly ahead of it; an unmeasured candidate is never ranked, because there is nothing to
        rank it on. So a measured healthy account beats an unmeasured one, and an unmeasured list takes the
        operator's declared order among the accounts with a fresh healthy reading (a funded key), then among the rest.
        """
        usable = [path for path in candidates if not ((row := rows.get(path)) is not None and row.is_ruled_out(now))]
        measured = [
            rows[path].headroom(order, now)
            for order, path in enumerate(usable)
            if path in rows and rows[path].is_fresh(now) and rows[path].is_measured
        ]
        if (chosen := choose(measured, current)) is not None:
            return chosen.account
        verified = [path for path in usable if (row := rows.get(path)) is not None and row.is_fresh(now)]
        return next(iter(verified or usable), None)

    @staticmethod
    def pick_scope(scope: str, owner: str = "") -> str:
        """Where the sticky pick of *scope* lives: a person's own pick when *owner* is named."""
        return f"owner:{owner}" if owner else scope

    @staticmethod
    def pool(kind: TokenKind, scope: str | None = None, *, owner: str = "") -> list[str]:
        """The accounts selection routes over, in declared order: *scope*'s list, or every scope's for ``None``.

        A stored OAuth pool is led by the environment's subscription token when it holds one; the token alone,
        with nothing stored, stays the unrouted credential it always was. A named *owner* has only their own.
        """
        if owner:
            return sourced_accounts(kind.value, owner) or []
        if scope is None:
            return list(dict.fromkeys(account for _, account in PassPathSelector.scoped_pool(kind)))
        return PassPathSelector._led_by_env(kind, PassPathSelector.configured_paths(kind, scope))

    @staticmethod
    def current_members(kind: TokenKind, *, owner: str = "") -> set[str]:
        accounts = set(PassPathSelector.pool(kind, owner=owner))
        if not owner and kind is TokenKind.OAUTH and PassPathSelector.read_account(ENV_OAUTH_ACCOUNT):
            accounts.add(ENV_OAUTH_ACCOUNT)
        return accounts

    @staticmethod
    def persons_only() -> dict[TokenKind, list[str]]:
        """The personal accounts to recheck, grouped by the kind of probe each permits."""
        owners = [identity.key for identity in OperatorIdentity.objects.order_by("pk")]
        return {
            kind: list(dict.fromkeys(path for owner in owners for path in PassPathSelector.pool(kind, owner=owner)))
            for kind in TokenKind
        }

    @staticmethod
    def scoped_pool(kind: TokenKind) -> list[tuple[str, str]]:
        """Every ``(scope, account)`` of the pool, ordered by scope then declared order."""
        return [
            (scope, account)
            for scope, entries in groupby(PassPathSelector.scoped_paths(kind), key=itemgetter(0))
            for account in PassPathSelector._led_by_env(kind, [path for _, path in entries])
        ]

    @staticmethod
    def read_account(account: str) -> str:
        return os.environ.get(_OAUTH_ENV_VAR, "").strip() if account == ENV_OAUTH_ACCOUNT else read_pass(account)

    @staticmethod
    def _led_by_env(kind: TokenKind, stored: list[str]) -> list[str]:
        if kind is TokenKind.OAUTH and stored and os.environ.get(_OAUTH_ENV_VAR, "").strip():
            return list(dict.fromkeys([ENV_OAUTH_ACCOUNT, *stored]))
        return stored

    @staticmethod
    def configured_paths(kind: TokenKind, scope: str) -> list[str]:
        """The candidate list for *kind*, overlay scope then global (overlay wins whole)."""
        if (accounts := sourced_accounts(kind.value)) is not None:
            return accounts
        setting = LIST_SETTING[kind]
        stored = ConfigSetting.objects.get_effective(setting, scope=scope)
        if not stored and scope != GLOBAL_SCOPE:
            stored = ConfigSetting.objects.get_effective(setting)
        return PassPathSelector._as_path_list(stored)

    @staticmethod
    def scoped_paths(kind: TokenKind) -> list[tuple[str, str]]:
        """Every configured ``(scope, pass_path)`` for *kind*, ordered by scope then row."""
        if (accounts := sourced_accounts(kind.value)) is not None:
            return [(GLOBAL_SCOPE, account) for account in accounts]
        rows = ConfigSetting.objects.values_for_key_across_scopes(LIST_SETTING[kind])
        return [(scope, path) for scope, value in rows for path in PassPathSelector._as_path_list(value)]

    @staticmethod
    def _as_path_list(stored: object) -> list[str]:
        """Coerce a stored config value (a JSON list) to a deduped, order-preserving ``list[str]``."""
        if not isinstance(stored, list):
            return []
        seen: dict[str, None] = {}
        for item in stored:
            text = str(item).strip()
            if text:
                seen.setdefault(text, None)
        return list(seen)

    @staticmethod
    def all_configured_paths(kind: TokenKind) -> list[str]:
        """Every configured ``pass`` entry for *kind* across all scopes, order-preserving deduped."""
        return list(dict.fromkeys(path for _, path in PassPathSelector.scoped_paths(kind)))

    @staticmethod
    def _all_exhausted_error(kind: TokenKind, owner: str = "") -> AllTokensExhaustedError:
        candidates = PassPathSelector.pool(kind, owner=owner)
        rows = AnthropicTokenUsage.objects.filter(pass_path__in=candidates)
        # ``frees_up_at``, not ``earliest_reset``: the answer is when an account actually
        # re-arms (its blocking windows all clear), not the soonest reset it happens to
        # have on record. An account rejected on its 7-day window whose idle 5h window
        # rolls over every few minutes would otherwise report a reset in the PAST, and the
        # caller would park behind an instant that has already happened.
        resets = [row.frees_up_at for row in rows if row.is_exhausted and row.frees_up_at is not None]
        earliest = min(resets) if resets else None
        when = f" — earliest reset {earliest.isoformat()}" if earliest is not None else ""
        # Name the candidate accounts so the operator knows exactly which ones to
        # refill/check. A ``pass_path`` is a store path (already persisted, logged in
        # ``select``), never the token value — safe to surface in the loud error.
        reasons = describe_set_aside(candidates, timezone.now())
        accounts = f" (accounts: {'; '.join(reasons or candidates)})" if candidates else ""
        message = f"{ALL_TOKENS_EXHAUSTED_OPENING}{kind.value} {ALL_TOKENS_EXHAUSTED_SIGNATURE}{accounts}{when}"
        return AllTokensExhaustedError(message, earliest_reset=earliest)


_SELECTOR = PassPathSelector()


def oauth_prober() -> AccountProber:
    return AccountProber(reader=read_rate_limits, secret_reader=PassPathSelector.read_account)


def oauth_lane_available(*, scope: str = GLOBAL_SCOPE, skipping: frozenset[str] = frozenset(), owner: str = "") -> bool:
    return account_available(TokenKind.OAUTH, scope=scope, skipping=skipping, owner=owner)


def account_available(
    kind: TokenKind,
    *,
    scope: str = GLOBAL_SCOPE,
    skipping: frozenset[str] = frozenset(),
    owner: str = "",
    now: dt.datetime | None = None,
) -> bool:
    try:
        return PassPathSelector(now).select(kind, scope, persist_pick=False, skipping=skipping, owner=owner) is not None
    except AllTokensExhaustedError:
        return False


def readable_account_available(kind: TokenKind, *, owner: str = "", now: dt.datetime | None = None) -> bool:
    """Whether selection offers an account of the pool whose credential reads now; it sets no account aside."""
    walk = _ReadableWalk(kind, GLOBAL_SCOPE, owner, frozenset(), settle=False, now=now)
    try:
        return walk.first_readable(CREDENTIAL_TYPE[kind]) is not None
    except (CredentialError, SecretStoreError):
        return False


@dataclass(frozen=True)
class ReactiveLimit:
    """One account's mid-run limit as the SDK reported it — the account, and its own claim.

    *pass_path* is the account the failing dispatch signed with, resolved before the turn
    ran; ``None`` when no signer is known, so no login is blamed. *resets_at* and *weekly* are the
    SDK's own account-blind claim about the window, used ONLY to synthesize a verdict for
    an account that cannot be probed.
    """

    resets_at: dt.datetime
    weekly: bool
    pass_path: str | None = None

    def record_exhausted(self, pass_path: str, *, now: dt.datetime, prober: AccountProber) -> None:
        """Cache *pass_path*'s health after a reactive limit — its own PROBED windows, whatever they say.

        The SDK's limit signal names neither the binding window reliably nor the account that signed the failing
        request, so a verdict built from it can be wrong in both — including stamping another account's reset onto
        this row. Probing records what is true of THIS account; only an unreadable one falls back to the unverified
        synthesis, which the paid verdict never counts as spent. The token is read to sign the probe and never stored.
        """
        reading = prober.read(pass_path)
        if reading is None:
            set_aside(
                pass_path, SourceHealth.USAGE_WINDOW, now=now, reset=WindowReset(self.resets_at, weekly=self.weekly)
            )
        else:
            AnthropicTokenUsage.objects.record(pass_path, reading, now=now)


def record_reactive_exhaustion_and_reselect(
    *,
    scope: str,
    limit: ReactiveLimit,
    now: dt.datetime | None = None,
    prober: AccountProber | None = None,
    owner: str = "",
) -> str | None:
    """Record the account that hit a mid-run limit as exhausted, then re-select.

    A mid-run 5h/weekly limit is observed by the SDK, NOT the health cache — so without
    recording it the selector's sticky pick would route the SAME spent account again. This
    re-probes the account, caches its REAL windows (an unprobeable one falls back to an
    unverified verdict capped at ``HEALTH_TTL``), and re-consults the selector.

    ``limit.pass_path`` is the account the failing dispatch actually signed with, resolved
    before the turn ran. The sticky pointer is shared per scope and moves whenever another
    dispatch re-selects, so reading it HERE would attribute this limit — and this reset —
    to whichever account happens to be pinned minutes later. A caller with no signer (an
    unrouted harness resolving its credential lazily) has no account to blame: every login of
    the pool is read again and each records only what its own reading says.

    * returns the next healthy account's ``pass_path`` — another account is available, so the
        caller REQUEUES the task to rotate onto it rather than parking the whole lane;
    * raises :class:`AllTokensExhaustedError` (carrying the soonest instant any account frees
        up) when every account is now exhausted, so the caller parks the lane for auto-resume;
    * returns ``None`` when nothing is routed (no sticky account — an ambient-env or single
        unrouted credential), so the caller falls back to the existing lane park unchanged.
    """
    moment = now or timezone.now()
    reader = prober or oauth_prober()
    if limit.pass_path is not None:
        if limit.pass_path in _SELECTOR.current_members(TokenKind.OAUTH, owner=owner):
            limit.record_exhausted(limit.pass_path, now=moment, prober=reader)
    elif AnthropicActivePick.objects.pick_for(TokenKind.OAUTH.value, PassPathSelector.pick_scope(scope, owner)) is None:
        return None
    else:
        refresh_oauth_readings(
            _SELECTOR.pool(TokenKind.OAUTH, owner=owner), now=moment, prober=reader, only_stale=False
        )
    return _SELECTOR.select(TokenKind.OAUTH, scope, owner=owner)


@dataclass(slots=True)
class _ReadableWalk:
    """Selection over a pool until an account's credential reads; a settling walk sets a faulty account aside."""

    kind: TokenKind
    scope: str
    owner: str
    skipping: frozenset[str]
    settle: bool = True
    now: dt.datetime | None = None
    passed: set[str] = field(default_factory=set)

    def _next_account(self) -> str | None:
        if self.settle:
            return self._select_preferring_others()
        return PassPathSelector(self.now).select(
            self.kind, self.scope, persist_pick=False, skipping=self.skipping | self.passed, owner=self.owner
        )

    def _select_preferring_others(self) -> str | None:
        """The selection without *skipping*, or with them when nothing else is left to serve."""
        if self.skipping:
            with contextlib.suppress(AllTokensExhaustedError):
                return _SELECTOR.select(self.kind, self.scope, skipping=self.skipping, owner=self.owner)
        return _SELECTOR.select(self.kind, self.scope, owner=self.owner)

    def _leave_out(self, account: str, health: SourceHealth) -> None:
        if not self.settle:
            self.passed.add(account)
            return
        set_aside(account, health, now=timezone.now(), value="" if health is SourceHealth.INVALID else None)

    def first_readable(self, credential_type: type[Credential]) -> tuple[str, str] | None:
        """The first account offered whose credential reads, with its value; an unreadable mounted source stops.

        Other store errors can be checked against the remaining accounts and surface if none is available.
        """
        unreadable: list[SecretStoreError] = []
        try:
            while (account := self._next_account()) is not None:
                credential = credential_type(sources=_routed_sources(account), pass_path_override=account)
                try:
                    return account, credential.resolve()
                except AccountSourceError:
                    raise
                except SecretStoreError as exc:
                    unreadable.append(exc)
                    self._leave_out(account, SourceHealth.STORE_UNREADABLE)
                except CredentialError:
                    self._leave_out(account, SourceHealth.INVALID)
        except AllTokensExhaustedError:
            if unreadable:
                raise unreadable[-1] from None
            raise
        return None


def _routed_credential[C: Credential](
    kind: TokenKind, scope: str, credential_type: type[C], skipping: frozenset[str] = frozenset(), owner: str = ""
) -> C | None:
    """The selected account's credential, read once here."""
    read = _ReadableWalk(kind, scope, owner, skipping).first_readable(credential_type)
    if read is None:
        return None
    account, value = read
    return credential_type(sources=(RowSource(credential_type.spec.env_var, value),), pass_path_override=account)


def resolve_subscription_credential(
    *, scope: str = GLOBAL_SCOPE, skipping: frozenset[str] = frozenset()
) -> AnthropicSubscriptionCredential:
    """The subscription OAuth credential, routed to its selected account's ``pass`` entry.

    The subscription credential has NO built-in ``pass`` path. The selector reads *scope*
    (overlay then global) and, when that is empty, falls back to the cross-scope union, so
    an overlay-scoped account routes even for a global-scope request. Only when NO OAuth
    account is configured in any scope does the selector return no override, so the
    returned credential resolves ONLY from ``CLAUDE_CODE_OAUTH_TOKEN``; if that too is
    absent, :meth:`~teatree.llm.credentials.Credential.resolve` fails loud with a
    :class:`CredentialError` naming ``anthropic_oauth_pass_paths`` AND the empty scope —
    it never lands on a dead default. The scope is threaded in as ``missing_context`` so
    the loud error names it without this factory itself having to fail eagerly (a caller
    that only inspects or patches the credential is never blocked at construction).
    """
    refresh_oauth_readings(_SELECTOR.pool(TokenKind.OAUTH), now=timezone.now(), prober=oauth_prober())
    routed = _routed_credential(TokenKind.OAUTH, scope, AnthropicSubscriptionCredential, skipping)
    return routed or AnthropicSubscriptionCredential(missing_context=_empty_routing_note("OAuth", scope))


def resolve_owned_credential[C: Credential](
    kind: TokenKind, owner: str, credential_type: type[C], *, skipping: frozenset[str] = frozenset()
) -> C | None:
    """*owner*'s own account of *kind*, picked by usage like the instance's; ``None`` when they have none."""
    if kind is TokenKind.OAUTH:
        refresh_oauth_readings(_SELECTOR.pool(kind, owner=owner), now=timezone.now(), prober=oauth_prober())
    return _routed_credential(kind, GLOBAL_SCOPE, credential_type, skipping, owner)


def _routed_sources(account: str) -> tuple[CredentialSource, ...]:
    """The one source a routed account signs from, so an ambient key never signs for a pool account."""
    return (EnvSource(),) if account == ENV_OAUTH_ACCOUNT else (PassSource(),)


def _empty_routing_note(credential_label: str, scope: str) -> str:
    """A failure-message note: nothing is configured in *scope* nor in any other scope.

    Reached only when the cross-scope union is empty (the selector already tried the
    fallback), so a global-scope request names "any scope" and an overlay-scope request
    names its own scope plus "nor in any other scope".
    """
    where = "in any scope" if scope == GLOBAL_SCOPE else f"for scope {scope!r} (nor in any other scope)"
    return f"(no {credential_label} account is configured {where})"


def resolve_api_key_credential(*, scope: str = GLOBAL_SCOPE) -> AnthropicApiKeyCredential:
    """The metered API-key credential, routed to its selected account's ``pass`` entry.

    A routed pool key signs from the store alone, so an ambient ``ANTHROPIC_API_KEY`` never
    shadows it. Only when no pool key is configured in any scope does the credential resolve
    from ``ANTHROPIC_API_KEY``; absent that too,
    :meth:`~teatree.llm.credentials.Credential.resolve` fails loud naming the setting
    (and the empty scope, threaded in via ``missing_context``) rather than reading a
    dead default.
    """
    routed = _routed_credential(TokenKind.API_KEY, scope, AnthropicApiKeyCredential)
    return routed or AnthropicApiKeyCredential(missing_context=_empty_routing_note("API-key", scope))


def api_key_lane_available(*, scope: str = GLOBAL_SCOPE) -> bool:
    """Whether a metered dispatch in *scope* would actually get a key — asked before failing over.

    The question is not "is one configured" but "does one RESOLVE", so it is answered the
    only way that cannot be wrong: by resolving the credential the dispatch would use. That
    covers both ways the metered lane is unusable — nothing routed in any scope and no
    ``ANTHROPIC_API_KEY`` (a plain :class:`CredentialError`), and every configured key
    freshly out of credits (:class:`AllTokensExhaustedError`, its subclass). The resolved
    value is discarded unread; a secret never leaves this frame.
    """
    try:
        resolve_api_key_credential(scope=scope).resolve()
    except CredentialError:
        return False
    return True


def active_overlay_scope() -> str:
    """The pinned overlay's routing scope.

    Empty (the :data:`GLOBAL_SCOPE` sentinel) when no overlay is active, so the
    selector's overlay→global fallback lands on the global routing list unchanged.
    """
    return pinned_overlay_name() or GLOBAL_SCOPE
