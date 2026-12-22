"""Slack review-broadcast scanner.

Polls one or more Slack channels for messages that broadcast MR/PR URLs and
queues reviewer dispatch when the MRs are still open. Sibling to
:class:`teatree.loop.scanners.slack_review_intent.SlackReviewIntentScanner`,
which handles the reaction/mention-triggered path; this scanner is the
channel-poll path for any review-channel-style broadcast channel the overlay
opts into.

Behaviour per scanned broadcast
-------------------------------

The scanner extracts every MR URL from the message text, classifies the set
via the injected :class:`MrStateClassifier`, persists a
:class:`teatree.core.models.ScannedBroadcast` row (idempotent on
``(channel, slack_ts)``), and reacts on the Slack message:

* **Every MR approved on the forge** → ``:white_check_mark:`` on whichever
    read first sees the last approval, never while a link in the message is
    unread; **one MR read unapproved** → the bot's own check comes off. Both
    go through :meth:`OutcomeReactor.sync_approval_check`, deduped against
    existing reactors and the ``OutboundClaim`` ledger. All merged + approved
    also skips reviewer dispatch.
* **Somebody else already took the review** → no dispatch: a person's reaction
    (any emoji) or thread reply on the broadcast from outside the self-set
    (owner + bot), or — via the injected ``review_taken`` probe — a person's
    note or approval on the MR, which pins the row ``taken``. Read when the post
    is first seen; a review that started is never stopped by it.
* **At least one open MR** → emit one ``slack.review_intent`` signal per
    open MR (the dispatcher routes each to the ``t3:reviewer`` agent). No
    ``:eyes:`` reaction is posted: a claim reaction must appear only at
    review-DONE, never at discovery. The review-intent dispatch
    itself is gated on the review-loop-enabled state, so a stopped review
    loop queues nothing.

Idempotency
-----------

The :class:`ScannedBroadcast` ledger key ``(channel, slack_ts)`` makes
re-scanning safe: one row per broadcast, whatever the tick count. A
re-classification (pending → all_merged once the last open MR closes)
updates the row and re-reacts.

Emission is gated separately, on
:attr:`~teatree.core.models.ScannedBroadcast.awaiting_reviewer_dispatch` —
a pending broadcast no reviewer task covers is emitted again, so a dispatch
lost to a dead worker or an exhausted budget is recoverable rather than
unreachable forever. Duplicate work is prevented downstream, where
``persist_agent_actions`` reuses the existing Ticket + open reviewing Task.

Channel-list and MR-state lookup are dependency-injected
-------------------------------------------------------

Both the per-channel message fetcher and the MR-state classifier are
function parameters on the scanner, not protocol methods on the
backend. This keeps the scanner unit-testable without expanding the
:class:`MessagingBackend` protocol.
The production wiring is :class:`BackendChannelHistoryFetcher` (delegating
to :meth:`MessagingBackend.fetch_channel_history`) and
:class:`teatree.loop.scanners.slack_broadcast_mr_classifier.ForgeMrStateClassifier`
(GitLab HTTP); the tick-jobs builder resolves the
overlay's broadcast channel list and passes it in, keeping the scanner
overlay-agnostic.
"""

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from operator import methodcaller
from typing import ClassVar, NamedTuple, Protocol

import httpx
from django.core.cache import cache
from django.db import OperationalError, ProgrammingError

from teatree.core import overlay_loader
from teatree.core.backend_protocols import MessagingBackend, MessagingReadRefusedError
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.models import BroadcastObservation, ScanCursor, ScannedBroadcast
from teatree.core.self_forge_identities import ForgeLogins, MergeRequestAuthor
from teatree.loop.owned_urls_hook import get_owned_urls_hook
from teatree.loop.owner_identity import mentioned_user_ids
from teatree.loop.review_claim_signals import filter_review_intent_signals, resolve_self_slack_ids
from teatree.loop.review_request_tracker import review_request_messages
from teatree.loop.scanners.base import ChannelIds, ScannerError, ScanSignal, channel_ids
from teatree.loop.scanners.review_channel_assignments import ChannelAsk
from teatree.loop.scanners.scan_deadline import scan_deadline_near
from teatree.loop.scanners.slack_broadcast_claims import ReviewTakenProbe, claimed_by_other, not_taken_on_the_forge
from teatree.loop.scanners.slack_broadcast_connect import (
    ConnectChannelBotRestrictedError,
    OutcomeReactor,
    approval_check_settled,
)
from teatree.loop.scanners.slack_broadcast_records import record_person_asks, seed_review_request_posts
from teatree.types import RawAPIDict
from teatree.url_classify import find_pr_urls
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)
_UNREADABLE_LINK_BACKOFF_SECONDS = 300


def _unreadable_project_link(error: ScannerError) -> bool:
    cause = error.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        status = cause.response.status_code
        return status == httpx.codes.NOT_FOUND or (
            status == httpx.codes.FORBIDDEN and "scope" not in cause.response.text.lower()
        )
    match = re.search(r"\bHTTP (404|403)\b", error.detail, flags=re.IGNORECASE)
    return match is not None and (match.group(1) == "404" or "scope" not in error.detail.lower())


def _unreadable_link_cache_key(url: str) -> str:
    return f"slack-broadcast-unreadable:{sha256(url.encode()).hexdigest()}"


@dataclass(frozen=True, slots=True)
class MrState:
    """Per-MR snapshot the classifier returns for one URL.

    ``merged`` and ``approved`` are the two flags the classifier needs to
    surface; everything else (CI status, draft flag, reviewer list) is
    out of scope — the existing reviewer-agent pipeline
    handles those once the URL reaches it. ``approved`` is ``None`` when the
    approvals read failed.

    ``author_username`` carries the MR author's forge username (GitLab
    ``author.username``) so the scanner can skip
    the ``:eyes:`` review reaction on the user's own MR broadcasts.
    Empty when the classifier could not read it — treated as "not mine".

    ``head_sha`` carries the MR's current head commit so the review-intent
    signal can seed ``Ticket.extra["reviewed_sha"]`` the same way the
    forge-assignment path does. Without it the whole at-head dedup chain
    (``review_discharged_at``, ``mark_reviewed_externally``'s stamp,
    ``ReviewedPrHeadJudge``) has nothing to key on and a broadcast MR is
    reviewed exactly once, forever. The classifier
    already fetches the full forge JSON, so this costs no extra I/O. Empty
    when the classifier could not read it — a fail-open "unknown head", never
    treated as a moved head.
    """

    url: str
    merged: bool
    approved: bool | None
    author_username: str = ""
    head_sha: str = ""
    #: The forge's own read of the merge request (its author and source branch); empty when none was read.
    forge_facts: RawAPIDict = field(default_factory=dict, compare=False)


class _ReadLinks(NamedTuple):
    urls: list[str]
    states: list[MrState]
    classification: ScannedBroadcast.Classification
    linked: int


MrStateClassifier = Callable[[Sequence[str]], list[MrState]]
"""Function that maps a list of MR URLs to per-URL :class:`MrState` records.

Injected into the scanner so tests can supply a fake while the
production wiring is a separate classifier. The function
must preserve URL order and length — the scanner zips back to the
input list for downstream signal emission.
"""


class ChannelHistoryFetcher(Protocol):
    """Function-style fetcher for the recent messages in one channel.

    The production implementation will call ``conversations.history`` on
    the Slack backend; the test path supplies an in-memory dict. Kept
    as a Protocol so the scanner does not depend on a concrete fetcher
    class.
    """

    def __call__(self, *, channel: str) -> Sequence[RawAPIDict]: ...


def _extract_mr_urls(text: str) -> list[str]:
    """Return every MR/PR URL in *text* in source order, deduplicated."""
    return list(dict.fromkeys(raw.rstrip("/").split("#")[0] for raw in find_pr_urls(text)))


def _classify(states: Sequence[MrState]) -> ScannedBroadcast.Classification:
    """Reduce per-MR states to one broadcast-level classification.

    ``all_merged`` requires every MR merged AND approved; any other
    combination is ``pending`` (the reviewer-dispatch path handles the
    open subset).
    """
    if not states:
        return ScannedBroadcast.Classification.PENDING
    if all(state.merged and state.approved for state in states):
        return ScannedBroadcast.Classification.ALL_MERGED
    return ScannedBroadcast.Classification.PENDING


def _open_subset(states: Sequence[MrState]) -> list[MrState]:
    return [state for state in states if not state.merged]


def _first_url(states: Sequence[MrState]) -> str:
    return states[0].url if states else ""


@dataclass(slots=True)
class SlackBroadcastsScanner:
    """Scan one or more Slack channels for MR-broadcast messages.

    *channels* is the explicit list of channel ids to poll; the
    overlay-driven channel list (per the architectural
    clarification) is resolved by the tick-jobs builder and passed in
    here, keeping the scanner overlay-agnostic. *fetch_channel_history*
    is the per-channel message fetcher; *classify_mrs* maps MR URLs to
    :class:`MrState` records.
    """

    backend: MessagingBackend
    channels: ChannelIds
    fetch_channel_history: ChannelHistoryFetcher
    classify_mrs: MrStateClassifier
    overlay: str = ""
    # The current user's forge username. When every open MR in a
    # broadcast is authored by this username the ``:eyes:`` review reaction
    # and reviewer-dispatch signals are skipped — you don't review your own
    # MR. Empty disables the filter (legacy callers keep reacting on every
    # pending broadcast). Sibling of the review-sweep own-author exclusion.
    current_gitlab_username: str = ""
    owner_identities: tuple[str, ...] = field(default_factory=tuple)
    # The forge-side "somebody else already reviews this" probe, asked only for
    # the open MRs of a broadcast still awaiting dispatch. ``None`` keeps a legacy
    # caller on the Slack-side signals alone.
    review_taken: ReviewTakenProbe | None = None
    monotonic: Callable[[], float] = time.monotonic
    cursor_prefix: str = ""
    colleague_action: ClassVar[str] = COLLEAGUE_PR_REVIEW
    name: str = field(default="slack_broadcasts", init=False)
    _self_slack_ids: frozenset[str] = field(default_factory=frozenset, init=False)
    _skipped_links: dict[str, set[str]] = field(default_factory=dict, init=False)
    _read_through: set[str] = field(default_factory=set, init=False)
    _failed_posts: dict[str, set[str]] = field(default_factory=dict, init=False)
    _states_read: dict[str, MrState] | None = field(default=None, init=False)

    def scan(self) -> list[ScanSignal]:
        self._states_read = {}
        try:
            return self._scan_channels()
        finally:
            self._states_read = None

    def _scan_channels(self) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        self._skipped_links = {}
        self._read_through = set()
        self._failed_posts = {}
        self._self_slack_ids = resolve_self_slack_ids(self.backend, user_id=self._user_id())
        try:
            for channel in channel_ids(self.channels):
                # Isolate each channel — one channel's fetch/handle failure
                # must not starve the channels queued after it. ScannerError
                # (auth / rate-limit from the classifier) and the DB-not-migrated
                # OperationalError/ProgrammingError still propagate: they are
                # not per-channel faults and belong to the dispatcher's error surface / the pre-migration skip below.
                try:
                    signals.extend(self._scan_channel(channel))
                except (ConnectChannelBotRestrictedError, ScannerError, OperationalError, ProgrammingError):
                    raise
                except Exception:
                    logger.exception("SlackBroadcastsScanner failed on channel %s", channel)
                    continue
        except (OperationalError, ProgrammingError):
            # ``ScannedBroadcast`` lives in core migration 0028; an
            # install that hasn't run migrations yet raises "no such
            # table" or "relation does
            # not exist" (``ProgrammingError``) the first
            # time we hit ``ScannedBroadcast.record``. Skipping
            # silently here keeps the rest of the scanner registry
            # running on a pre-migration install instead of spamming
            # a per-tick traceback. Sibling pattern lives in
            # :class:`IncomingEventsScanner`. Transient OperationalError
            # (lock timeout, connection drop) and any other DatabaseError
            # keep propagating to ``tick._run_job``.
            logger.info(
                "SlackBroadcastsScanner: teatree_scanned_broadcast unavailable (DB not migrated yet) — skipping",
            )
            return []
        if self._skipped_links:
            counts = {repo: len(urls) for repo, urls in sorted(self._skipped_links.items())}
            repositories = ", ".join(f"{repo} ({count})" for repo, count in counts.items())
            signals.append(
                ScanSignal(
                    kind="slack.broadcast_unreadable_links",
                    summary=f"Broadcast links unreadable: {repositories}",
                    payload={"repositories": counts, "overlay": self.overlay},
                )
            )
        return signals

    def _scan_channel(self, channel: str) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        scope = f"{self.cursor_prefix}{channel}"
        messages = ScanCursor.objects.resumed(
            scope, list(self.fetch_channel_history(channel=channel)), key=methodcaller("get", "ts")
        )
        failed = self._failed_posts.setdefault(channel, set())
        for read, message in enumerate(messages):
            if read and scan_deadline_near(self.monotonic):
                logger.info(
                    "SlackBroadcastsScanner: read %d of %d message(s) in %s; the next pass resumes after %s",
                    read,
                    len(messages),
                    channel,
                    messages[read - 1].get("ts"),
                )
                return signals
            handled = self._handle_isolated(channel, message)
            signals.extend(handled or [])
            if isinstance(ts := message.get("ts"), str):
                if handled is None:
                    failed.add(ts)
                ScanCursor.objects.read(scope, ts)
        ScanCursor.objects.finish(scope)
        self._read_through.add(channel)
        return signals

    def read_through(self, channel: str) -> bool:
        """Whether the last pass read every post of *channel* it was handed, the deadline cutting none."""
        return channel in self._read_through

    def failed_posts(self, channel: str) -> frozenset[str]:
        """The posts of *channel* whose handling failed in the last pass."""
        return frozenset(self._failed_posts.get(channel, ()))

    def _handle_isolated(self, channel: str, message: RawAPIDict) -> list[ScanSignal] | None:
        """The message's signals, or ``None`` when handling it failed."""
        try:
            return self._handle_message(channel, message)
        except (ConnectChannelBotRestrictedError, ScannerError):
            # A classifier auth / rate-limit failure is a recoverable
            # scanner-wide error, not a per-message parse fault — surface it
            # to the dispatcher instead of masking it as a skipped
            # message. Connect-restriction is likewise loud.
            raise
        except Exception:
            logger.exception("SlackBroadcastsScanner failed on message %s in %s", message.get("ts"), channel)
            return None

    def recheck_messages_naming(self, slug: str, pr_id: int, *, skip: tuple[str, str] = ("", "")) -> None:
        """Re-read every review-request message naming the MR and bring its green check in line with the forge."""
        for channel, ts, _url in review_request_messages(slug, pr_id):
            if (channel, ts) == skip:
                continue
            try:
                message = self.backend.fetch_message(channel=channel, ts=ts)
            except MessagingReadRefusedError as refused:
                logger.warning("Review request %s in %s left as it is: %s", ts, channel, refused.error_code)
                continue
            if (read := self._read_links(message)) is not None:
                self._sync_approval_check(channel, ts, read.states, message, linked=read.linked)

    def _read_links(self, message: RawAPIDict) -> _ReadLinks | None:
        text = message.get("text")
        if not isinstance(text, str) or not text:
            return None
        owned_urls = get_owned_urls_hook() or (lambda urls: urls)
        mr_urls = owned_urls(_extract_mr_urls(text))
        if not mr_urls:
            return None
        linked = len(mr_urls)
        link_hooks = [overlay.broadcast_links for overlay in overlay_loader.get_all_overlays().values()]
        read_links = next((hook for hook in link_hooks if hook is not None), None)
        if read_links is None:
            states, skipped = self._classify_links(mr_urls)
            if not states:
                return None
            pending = ScannedBroadcast.Classification.PENDING
            return _ReadLinks(mr_urls, states, pending if skipped else _classify(states), linked)
        links = read_links(mr_urls, self._read_states)
        if not links.decidable:
            return None
        return _ReadLinks(list(links.urls), list(links.states), _classify(links.states), linked)

    def _handle_message(self, channel: str, message: RawAPIDict) -> list[ScanSignal]:
        ts = message.get("ts")
        if not isinstance(ts, str) or not ts or self._settled(channel, ts, message):
            return []
        if (read := self._read_links(message)) is None:
            return []
        text, states = str(message["text"]), read.states
        observation = BroadcastObservation(
            channel=channel,
            slack_ts=ts,
            mr_urls=read.urls,
            classification=read.classification.value,
            overlay=self.overlay,
        )
        row = ScannedBroadcast.record(observation)
        self._sync_approval_check(channel, ts, states, message, linked=read.linked)
        if row is None:
            return []
        seed_review_request_posts(
            channel=row.channel,
            ts=row.slack_ts,
            states=states,
            owner_identities=self.owner_identities,
            overlay=self.overlay,
        )
        if user_named := self._user_named(text):
            ask = ChannelAsk(self._user_id(), row.channel, row.slack_ts, self.overlay)
            record_person_asks(ask, states, ours=self._authored_by_owner)
        return self._apply_classification(row, states, message, user_named=user_named)

    @staticmethod
    def _settled(channel: str, ts: str, message: RawAPIDict) -> bool:
        return ScannedBroadcast.all_merged(channel=channel, slack_ts=ts) and approval_check_settled(
            channel, ts, message
        )

    def _classify_links(self, mr_urls: Sequence[str]) -> tuple[list[MrState], bool]:
        states: list[MrState] = []
        skipped = False
        for url in mr_urls:
            key = _unreadable_link_cache_key(url)
            link_skipped = bool(cache.get(key))
            if not link_skipped:
                try:
                    states.extend(self._read_states([url]))
                except ScannerError as exc:
                    if not _unreadable_project_link(exc):
                        raise
                    cache.set(key, "unreadable", timeout=_UNREADABLE_LINK_BACKOFF_SECONDS)
                    link_skipped = True
            if link_skipped:
                skipped = True
                ref = pr_ref_from_url(url)
                repository = ref.slug if ref is not None else url
                self._skipped_links.setdefault(repository, set()).add(url)
        return states, skipped

    def _read_states(self, urls: Sequence[str]) -> list[MrState]:
        if self._states_read is None:
            return self.classify_mrs(urls)
        if missing := [url for url in urls if url not in self._states_read]:
            self._states_read.update(zip(missing, self.classify_mrs(missing), strict=False))
        return [self._states_read[url] for url in urls if url in self._states_read]

    def _user_named(self, text: str) -> bool:
        user_id = self._user_id()
        if not user_id:
            return False
        return user_id in mentioned_user_ids(text)

    def _apply_classification(
        self,
        row: ScannedBroadcast,
        states: Sequence[MrState],
        message: RawAPIDict,
        *,
        user_named: bool,
    ) -> list[ScanSignal]:
        if row.classification == ScannedBroadcast.Classification.ALL_MERGED:
            self._recheck_siblings(row, states)
            return []
        open_states = _open_subset(states)
        if self._all_authored_by_me(open_states):
            # Every open MR in this broadcast is the user's own — there
            # is nothing to dispatch a reviewer for on one's own MR.
            return []
        if not user_named and claimed_by_other(message, self.backend, self._self_slack_ids):
            # A colleague reacted on or replied under this broadcast: they took the
            # review. Dispatching ``t3:reviewer`` anyway duplicates their work.
            # An explicit ``<@user_slack_id>`` mention re-opens dispatch.
            return []
        if not user_named:
            open_states = not_taken_on_the_forge(row, open_states, self.review_taken)
            if not open_states:
                return []
        # The ``:eyes:`` reaction is a CLAIM and must not be posted at
        # discovery time — only when a review is DONE (the FSM transition path
        # posts the outcome reaction). A review-intent dispatch is the
        # work-queue signal; when the review loop is stopped it must not fire.
        return filter_review_intent_signals(
            _signal_for_pending_mr(state, row, overlay=self.overlay) for state in open_states
        )

    def _user_id(self) -> str:
        return getattr(self.backend, "user_id", "")

    def _all_authored_by_me(self, open_states: Sequence[MrState]) -> bool:
        """True when every open MR belongs to an owner identity."""
        if not open_states:
            return False
        return all(self._authored_by_owner(state) for state in open_states)

    def _authored_by_owner(self, state: MrState) -> bool:
        return MergeRequestAuthor.who_wrote(
            state.url,
            state.author_username,
            login=ForgeLogins(self.current_gitlab_username, tuple(self.owner_identities)),
            overlay=self.overlay,
        ).ours

    def _recheck_siblings(self, row: ScannedBroadcast, states: Sequence[MrState]) -> None:
        """Once a broadcast resolves to all-merged, re-read every other message naming one of its MRs."""
        for ref in {ref for state in states if (ref := pr_ref_from_url(state.url)) is not None}:
            self.recheck_messages_naming(ref.slug, ref.pr_id, skip=(row.channel, row.slack_ts))

    def _sync_approval_check(
        self, channel: str, ts: str, states: Sequence[MrState], message: RawAPIDict, *, linked: int
    ) -> None:
        OutcomeReactor(self.backend).sync_approval_check(
            channel, ts, [state.approved for state in states], linked=linked, message=message, target=_first_url(states)
        )


@dataclass(slots=True)
class BackendChannelHistoryFetcher:
    """Production :class:`ChannelHistoryFetcher` — delegates to the messaging backend.

    Wraps :meth:`MessagingBackend.fetch_channel_history` so the scanner
    stays overlay-agnostic and tests can keep injecting a plain
    dict-based fetcher. Returned messages are passed through unchanged
    (the backend already stamps ``channel`` on each entry).
    """

    backend: MessagingBackend
    limit: int = 50

    def __call__(self, *, channel: str) -> list[RawAPIDict]:
        return self.backend.fetch_channel_history(channel=channel, limit=self.limit)


def _signal_for_pending_mr(state: MrState, row: ScannedBroadcast, *, overlay: str) -> ScanSignal:
    """Build the ``slack.review_intent`` signal for one open MR in a broadcast.

    Reuses the existing signal shape so the dispatcher routes through
    ``review_request_dispatch`` to the ``t3:reviewer`` agent — no new
    signal kind, no parallel dispatch path.

    ``head_sha`` rides the payload so ``persistence._handle_reviewer`` seeds
    ``Ticket.extra["reviewed_sha"]`` — the key every downstream at-head check
    reads. Without a recorded SHA a broadcast-discovered MR is reviewed once and
    then invisible to a colleague's later push.
    """
    mr_url = state.url
    return ScanSignal(
        kind="slack.review_intent",
        summary=f"Review intent (broadcast): {mr_url}",
        payload={
            "url": mr_url,
            "mr_url": mr_url,
            "head_sha": state.head_sha,
            "channel": row.channel,
            "ts": row.slack_ts,
            "trigger": "broadcast",
            "overlay": overlay,
            "broadcast_id": row.pk,
        },
    )
