"""The minute's read of a review channel: only unseen posts reach the broadcast handler; an idle minute builds none."""

from dataclasses import dataclass, field

from django.test import TestCase

from teatree.core.models import BroadcastObservation, LoopState, ScanCursor, ScannedBroadcast
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.review_channel_fresh_posts import FreshPostsFetcher, FreshReviewPostsScanner
from teatree.loop.scanners.slack_broadcasts import ChannelHistoryFetcher
from teatree.types import RawAPIDict

CHANNEL = "C0REVIEWS"


@dataclass
class _Channel:
    """Slack's history read of one channel, newest first, counting the reads."""

    messages: list[RawAPIDict] = field(default_factory=list)
    reads: int = 0

    def fetch_channel_history(self, *, channel: str, limit: int) -> list[RawAPIDict]:
        assert channel == CHANNEL
        self.reads += 1
        return list(reversed(self.messages))[:limit]

    def post(self, ts: str) -> None:
        self.messages.append({"ts": ts, "text": f"Ready for review {ts}"})


@dataclass
class _Broadcasts:
    """The broadcast scanner the fresh pass builds: records what it was handed, says how its pass went."""

    handed: list[list[str]] = field(default_factory=list)
    reads_through: bool = True
    failing: frozenset[str] = frozenset()

    def build(self, fetch: ChannelHistoryFetcher) -> "_Broadcasts":
        self.handed.append([str(message["ts"]) for message in fetch(channel=CHANNEL)])
        return self

    @staticmethod
    def scan() -> list[ScanSignal]:
        return [ScanSignal(kind="slack.review_intent", summary="one post")]

    def read_through(self, channel: str) -> bool:
        assert channel == CHANNEL
        return self.reads_through

    def failed_posts(self, channel: str) -> frozenset[str]:
        assert channel == CHANNEL
        return self.failing


class TestTheFreshPostsOfAReviewChannel(TestCase):
    def setUp(self) -> None:
        self.channel = _Channel()
        self.fetch = FreshPostsFetcher(backend=self.channel)  # type: ignore[arg-type]

    def test_the_first_read_hands_over_every_post_not_recorded_yet(self) -> None:
        self.channel.post("100.000001")
        self.channel.post("100.000002")
        ScannedBroadcast.record(
            BroadcastObservation(channel=CHANNEL, slack_ts="100.000001", mr_urls=[], classification="pending")
        )

        assert [message["ts"] for message in self.fetch(channel=CHANNEL)] == ["100.000002"]

    def test_a_post_marked_seen_is_not_handed_over_again_and_a_newer_one_is(self) -> None:
        self.channel.post("100.000001")
        self.fetch.mark_seen(CHANNEL, self.fetch(channel=CHANNEL))

        assert self.fetch(channel=CHANNEL) == []
        self.channel.post("100.000010")
        assert [message["ts"] for message in self.fetch(channel=CHANNEL)] == ["100.000010"]

    def test_reading_the_posts_alone_marks_nothing_seen(self) -> None:
        self.channel.post("100.000001")
        self.fetch(channel=CHANNEL)

        assert [message["ts"] for message in self.fetch(channel=CHANNEL)] == ["100.000001"]

    def test_the_mark_never_moves_back(self) -> None:
        self.channel.post("100.000010")
        self.fetch.mark_seen(CHANNEL, self.fetch(channel=CHANNEL))
        self.fetch.mark_seen(CHANNEL, [{"ts": "100.000001", "text": "older"}])
        self.channel.messages = [{"ts": "100.000001", "text": "older"}]

        assert self.fetch(channel=CHANNEL) == []
        assert ScanCursor.objects.last_read(f"fresh-seen:{CHANNEL}") == "100.000010"

    def test_a_message_without_a_readable_time_is_skipped(self) -> None:
        self.channel.messages = [{"text": "no ts"}, {"ts": "not-a-time", "text": "?"}]

        assert self.fetch(channel=CHANNEL) == []


class TestTheMinutesPass(TestCase):
    def setUp(self) -> None:
        self.channel = _Channel()
        self.broadcasts = _Broadcasts()
        self.scanner = FreshReviewPostsScanner(
            (CHANNEL,),
            FreshPostsFetcher(backend=self.channel),  # type: ignore[arg-type]
            self.broadcasts.build,  # type: ignore[arg-type]
        )

    def test_a_new_post_goes_to_the_broadcast_handler(self) -> None:
        self.channel.post("100.000001")

        assert [signal.kind for signal in self.scanner.scan()] == ["slack.review_intent"]
        assert self.broadcasts.handed == [["100.000001"]]

    def test_an_idle_minute_builds_no_broadcast_scanner(self) -> None:
        self.channel.post("100.000001")
        self.scanner.scan()

        assert self.scanner.scan() == []
        assert self.broadcasts.handed == [["100.000001"]]

    def test_the_posts_of_a_pass_the_deadline_cut_are_handed_over_again_the_next_minute(self) -> None:
        self.channel.post("100.000001")
        self.broadcasts.reads_through = False
        self.scanner.scan()

        self.broadcasts.reads_through = True
        self.scanner.scan()
        self.scanner.scan()

        assert self.broadcasts.handed == [["100.000001"], ["100.000001"]]

    def test_a_post_that_fails_every_minute_is_tried_three_times_then_left_to_the_full_pass(self) -> None:
        self.channel.post("100.000001")
        self.broadcasts.failing = frozenset({"100.000001"})

        with self.assertLogs("teatree.loop.scanners.review_channel_fresh_posts", level="WARNING") as said:
            for _minute in range(5):
                self.scanner.scan()

        assert self.broadcasts.handed == [["100.000001"]] * 3
        assert len(said.records) == 1
        assert "100.000001" in said.records[0].getMessage()

    def test_a_post_that_failed_once_and_then_passed_starts_its_tries_afresh_later(self) -> None:
        self.channel.post("100.000001")
        self.broadcasts.failing = frozenset({"100.000001"})
        self.scanner.scan()
        self.broadcasts.failing = frozenset()
        self.scanner.scan()

        assert not ScanCursor.objects.last_read(f"fresh-tries:{CHANNEL}:100.000001")

    def test_a_stopped_review_loop_reads_nothing(self) -> None:
        LoopState.objects.disable("review")
        self.channel.post("100.000001")

        assert self.scanner.scan() == []
        assert (self.channel.reads, self.broadcasts.handed) == (0, [])
