"""The review-channel scanner measured on the real channel, and a new broadcast replayed through it with no I/O."""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from operator import methodcaller

from django.db import transaction

from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ScanCursor
from teatree.core.review.review_taken import ReviewTaken
from teatree.loop.dispatch import dispatch
from teatree.loop.dispatch_tables import AGENT_BY_KIND
from teatree.loop.phases.scan import scanner_budget_seconds
from teatree.loop.scanners.base import ScanSignal, channel_ids
from teatree.loop.scanners.scan_deadline import current_scan_deadline, scan_deadline_near
from teatree.loop.scanners.slack_broadcast_claims import ReviewTakenProbe
from teatree.loop.scanners.slack_broadcasts import (
    ChannelHistoryFetcher,
    MrState,
    MrStateClassifier,
    SlackBroadcastsScanner,
)
from teatree.loop.tick_budget import bounded_pass
from teatree.ops.models import UnreadableBroadcastLink
from teatree.types import ChannelReadRefusedError, RawAPIDict, ScannerError, ts_seconds
from teatree.url_classify import find_pr_urls

REVIEW_INTENT = "slack.review_intent"


class _History:
    """One channel's messages in the order the scanner resumes them; a cut pass is told by the scan's own clock."""

    def __init__(self, channel: str, messages: list[RawAPIDict]) -> None:
        self.channel = channel
        self.resumed = ScanCursor.objects.resumed(channel, messages, key=methodcaller("get", "ts"))
        self.before = self._cursor()
        self.ticks = 0
        self.cut = False

    def _cursor(self) -> str | None:
        return ScanCursor.objects.last_read(self.channel)

    def tick(self, now: float) -> None:
        """The scan asks the clock once before each message after the first, and stops on the first yes."""
        self.ticks += 1
        self.cut = scan_deadline_near(lambda: now)

    @property
    def left(self) -> int:
        return len(self.resumed) - self.ticks if self.cut else 0

    @property
    def stuck(self) -> bool:
        """Cut by its deadline with no stored cursor, or with the one the previous pass left."""
        return self.cut and self._cursor() in {None, self.before}

    @property
    def unreached(self) -> list[RawAPIDict]:
        return self.resumed[self.ticks :] if self.cut else []


@dataclass(slots=True)
class _CountedHistory:
    """The scanner's own channel read; an empty answer is asked again so a refused channel is told from a quiet one."""

    fetch: ChannelHistoryFetcher
    slack: MessagingBackend
    monotonic: Callable[[], float]
    histories: dict[str, _History] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)
    latest: _History = field(init=False)

    def __call__(self, *, channel: str) -> Sequence[RawAPIDict]:
        messages = self.fetch(channel=channel)
        if not messages:
            try:
                self.slack.fetch_channel_history_or_refuse(channel=channel, limit=1)
            except ChannelReadRefusedError as refused:
                self.refused[channel] = refused.error_code
        self.histories[channel] = self.latest = _History(channel, list(messages))
        return list(messages)

    def clock(self) -> float:
        now = self.monotonic()
        self.latest.tick(now)
        return now


@dataclass(slots=True)
class _Classified:
    classify: MrStateClassifier
    states: dict[str, MrState] = field(default_factory=dict)

    def __call__(self, urls: Sequence[str]) -> list[MrState]:
        states = self.classify(urls)
        self.states.update((state.url, state) for state in states)
        return states


@dataclass(slots=True)
class _Taken:
    probe: ReviewTakenProbe | None
    answers: dict[str, ReviewTaken] = field(default_factory=dict)

    def __call__(self, url: str) -> ReviewTaken:
        if url not in self.answers:
            self.answers[url] = self.probe(url) if self.probe is not None else ReviewTaken.FREE
        return self.answers[url]


@dataclass(frozen=True, slots=True)
class ChannelPass:
    budget: float
    window: float
    seconds: float
    signals: tuple[ScanSignal, ...]
    read: int
    left: int
    stuck: bool
    unreached: tuple[tuple[str, float], ...]
    refused: dict[str, str]
    unreadable: tuple[str, ...]
    failure: str
    states: dict[str, MrState]
    taken: _Taken

    @property
    def intents(self) -> tuple[ScanSignal, ...]:
        return tuple(signal for signal in self.signals if signal.kind == REVIEW_INTENT)

    @property
    def open_merge_requests(self) -> tuple[str, ...]:
        return tuple(url for url, state in self.states.items() if not state.merged)


def measure_pass(scanner: SlackBroadcastsScanner) -> ChannelPass:
    """One pass of the loop's own scan on the real channel; its rows and reactions are the ones the loop makes."""
    reads = _CountedHistory(scanner.fetch_channel_history, scanner.backend, scanner.monotonic)
    classified, taken = _Classified(scanner.classify_mrs), _Taken(scanner.review_taken)
    measured = replace(
        scanner, fetch_channel_history=reads, classify_mrs=classified, review_taken=taken, monotonic=reads.clock
    )
    budget = scanner_budget_seconds(scanner)
    failure = ""
    started = time.monotonic()
    with bounded_pass(budget):
        window = (current_scan_deadline() or started + budget) - started
        try:
            signals = measured.scan()
        except ScannerError as stopped:
            signals, failure = [], stopped.error_class.value
    seconds = time.monotonic() - started
    histories = reads.histories.values()
    return ChannelPass(
        budget=budget,
        window=window,
        seconds=seconds,
        signals=tuple(signals),
        read=sum(len(history.resumed) for history in histories),
        left=sum(history.left for history in histories),
        stuck=any(history.stuck for history in histories),
        unreached=tuple(
            (url, ts_seconds(message.get("ts")))
            for history in histories
            for message in history.unreached
            for url in find_pr_urls(str(message.get("text") or ""))
        ),
        refused=dict(reads.refused),
        unreadable=tuple(sorted({link.repository for link in UnreadableBroadcastLink.objects.counted()})),
        failure=failure,
        states=classified.states,
        taken=taken,
    )


class _SendsNothing(NoopMessagingBackend):
    @staticmethod
    def auth_test() -> RawAPIDict:
        return {"ok": True}


@dataclass(frozen=True, slots=True)
class Rebroadcast:
    url: str
    intents: int
    reviewer_dispatches: int


def broadcast_again(scanner: SlackBroadcastsScanner, passed: ChannelPass, url: str) -> Rebroadcast:
    """Replay *url* as a new broadcast through the scan, on what the pass read, then dispatch what it signals.

    The scan runs in a rolled-back transaction with no network call inside it: the history, the forge state and the
    review-taken answer are the pass's, and Slack is a connection that sends nothing. The merge request's approvals
    count as unread, so the new message never earns a reaction.
    """
    message: RawAPIDict = {"ts": f"{time.time():.6f}", "text": f"please review {url}"}
    state = replace(passed.states[url], approved=None)
    taken = passed.taken(url)
    replay = replace(
        scanner,
        backend=_SendsNothing(),
        fetch_channel_history=_only(channel_ids(scanner.channels)[0], message),
        classify_mrs=lambda _urls: [state],
        review_taken=lambda _url: taken,
    )
    with transaction.atomic():
        signals = replay.scan()
        transaction.set_rollback(True)
    reviewer = AGENT_BY_KIND[REVIEW_INTENT]
    dispatched = [
        action
        for action in dispatch(signals)
        if action.kind == "agent" and action.zone == reviewer and action.payload.get("url") == url
    ]
    intents = [signal for signal in signals if signal.kind == REVIEW_INTENT]
    return Rebroadcast(url=url, intents=len(intents), reviewer_dispatches=len(dispatched))


def _only(target: str, message: RawAPIDict) -> ChannelHistoryFetcher:
    def fetch(*, channel: str) -> list[RawAPIDict]:
        return [message] if channel == target else []

    return fetch
