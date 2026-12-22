"""ReviewNagScanner must nag both bot-tracked AND manually-broadcast MRs.

The ``ReviewNagScanner`` walks ``ReviewRequestPost`` rows on every tick.
Before, the only writers of those rows were the bot's review-request
flow (``record_review_request_post``); a manual post in the review channel
(detected by ``SlackBroadcastsScanner``) created a ``ScannedBroadcast`` row
but no ``ReviewRequestPost`` row, leaving the nag scanner blind to it.

The fix wires ``SlackBroadcastsScanner`` to also seed a ``ReviewRequestPost``
for every open MR it ingests, so both paths feed the same nag pipeline.
"""

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.config import TeaTreeConfig, UserSettings, cold_reader
from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import ReviewRequestPost
from teatree.core.review.review_candidate import is_self_authored
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.loop.scanners.slack_broadcasts import MrState, SlackBroadcastsScanner
from teatree.types import RawAPIDict
from tests._review_group import review_group_mention
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import disable_on_behalf_gate


@pytest.fixture(autouse=True)
def _gate_off(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    disable_on_behalf_gate(tmp_path_factory, monkeypatch)


CHANNEL = "C0DEMOCHAN1"
BOT_THREAD_TS = "1700000000.001"
MANUAL_TS = "1700000099.999"
MR_BOT = "https://gitlab.example.com/team/project/-/merge_requests/7400"
MR_MANUAL_OWNER = "https://gitlab.example.com/team/project/-/merge_requests/49"
MR_MANUAL_COLLEAGUE = "https://gitlab.example.com/team/project/-/merge_requests/50"


@pytest.fixture(autouse=True)
def _guard_confirms_absence() -> Iterator[None]:
    target = GuardTarget(channel_id=CHANNEL, channel_name="review", token="xoxb-test")
    with (
        patch("teatree.core.gates.review_request_guard.resolve_guard_target", return_value=target),
        patch(
            "teatree.core.gates.review_request_guard.reconcile_out_of_band",
            return_value=ReconcileResult(ReconcileStatus.ABSENT),
        ),
    ):
        yield


@dataclass
class FakeSlack:
    """In-memory messaging backend recording posts and reacts."""

    posts: list[dict[str, Any]] = field(default_factory=list)
    react_calls: list[tuple[str, str, str]] = field(default_factory=list)
    dm_channel: str = "D-USER"

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_reactions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        return {"ts": ts}  # a thread root nobody has reacted to — not paused

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        return []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return {"ok": True, "ts": f"reply.{len(self.posts)}"}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        return self.post_message(channel=channel, text=text, thread_ts=thread_ts)

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        return self.post_message(channel=channel, text=text, thread_ts=ts)

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return self.dm_channel

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://slack.example/{channel}/p{ts.replace('.', '')}"

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.react_calls.append((channel, ts, emoji))
        return {"ok": True}

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        self.react_calls.append((channel, ts, emoji))
        return {"ok": True}

    def resolve_usergroup_id(self, handle: str) -> str:
        return handle if handle == "S0REVIEWERS" else ""

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def auth_test(self) -> RawAPIDict:
        return {"ok": True}


@dataclass
class FakeHost:
    """A code host reporting every MR live-open, non-draft and unapproved.

    The nag fails CLOSED on an unverifiable merge request, so a scanner with no
    host nags nothing — this fixture is what makes the seeding question
    (does the nag scanner SEE the row?) answerable at all.
    """

    def get_pr_open_state(self, *, pr_url: str) -> Any:
        _ = pr_url
        return PrOpenState.OPEN

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return DraftState.NOT_DRAFT

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> dict[str, Any]:
        _ = (repo, pr_iid)
        return {"approvals_left": 1, "approved_by": [], "unresolved_resolvable": 0, "count": 0}

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return []

    user: str = "owner"
    author: str = "owner"

    def current_user(self) -> str:
        return self.user

    def get_pr_author(self, *, pr_url: str) -> str:
        if self.author != "owner":
            return self.author
        return "colleague" if pr_url == MR_MANUAL_COLLEAGUE else "owner"


def _fetcher(messages: dict[str, list[RawAPIDict]]):
    def fetch(*, channel: str) -> list[RawAPIDict]:
        return list(messages.get(channel, []))

    return fetch


def _classifier(states: dict[str, MrState]):
    def classify(urls):
        return [states[url] for url in urls]

    return classify


class TestReviewNagCoversBothPaths(TestCase):
    """Both bot-tracked AND manually-broadcast rows must get nagged."""

    def setUp(self) -> None:
        super().setUp()
        allow_slack_channels(CHANNEL)
        self.enterContext(review_group_mention("S0REVIEWERS"))
        enabled = TeaTreeConfig(user=UserSettings())
        patcher = patch("teatree.config.load_config", return_value=enabled)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nag_tracks_only_owner_authored_manual_broadcasts(self) -> None:
        # --- 1. Bot-created row (the existing path) ---
        record_review_request_post(
            mr_url=MR_BOT,
            slack_channel_id=CHANNEL,
            slack_thread_ts=BOT_THREAD_TS,
            overlay="",
        )

        # --- 2. Manually-posted row ---
        # A colleague (or the user) hand-posts an MR in the review channel,
        # outside the teatree review-request flow. The broadcast scanner
        # ingests it on the next tick — and must seed a ReviewRequestPost
        # row so the nag scanner can find it.
        backend = FakeSlack()
        history = {
            CHANNEL: [
                {
                    "text": f"please review {MR_MANUAL_OWNER} and {MR_MANUAL_COLLEAGUE}",
                    "ts": MANUAL_TS,
                    "user": "U_COLLEAGUE_POSTER",
                    "type": "message",
                }
            ]
        }
        states = {
            MR_MANUAL_OWNER: MrState(url=MR_MANUAL_OWNER, merged=False, approved=False, author_username="owner"),
            MR_MANUAL_COLLEAGUE: MrState(
                url=MR_MANUAL_COLLEAGUE, merged=False, approved=False, author_username="colleague"
            ),
        }
        SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
            owner_identities=("owner", "owner-alias"),
        ).scan()

        # The broadcast scanner must have seeded a ReviewRequestPost for
        # the manually-posted MR.
        assert ReviewRequestPost.objects.filter(mr_url=MR_MANUAL_OWNER).exists(), (
            "SlackBroadcastsScanner did not seed a ReviewRequestPost for the "
            "manually-broadcast MR — the nag scanner is blind to it."
        )
        assert not ReviewRequestPost.objects.filter(mr_url=MR_MANUAL_COLLEAGUE).exists()

        # --- 3. Both rows are now idle for > 2 days ---
        old = timezone.now() - dt.timedelta(days=3)
        ReviewRequestPost.objects.filter(mr_url__in=[MR_BOT, MR_MANUAL_OWNER]).update(created_at=old)

        # --- 4. The nag scanner must fire on BOTH threads ---
        nag_slack = FakeSlack()
        signals = ReviewNagScanner(messaging=nag_slack, host=FakeHost(), identities=("owner",)).scan()

        pinged_threads = {p["thread_ts"] for p in nag_slack.posts}
        assert BOT_THREAD_TS in pinged_threads, "ReviewNagScanner did not nag the bot-tracked MR thread"
        assert MANUAL_TS in pinged_threads, "ReviewNagScanner did not nag the owner's manually-broadcast MR thread"
        assert all(p["text"].endswith("could you please have another look?") for p in nag_slack.posts)
        kinds = [s.kind for s in signals]
        assert kinds.count("review_nag.ping") == 2, f"expected two pings, got {kinds}"

    def test_declared_bot_manual_broadcast_is_tracked_with_no_aliases(self) -> None:
        history = {
            CHANNEL: [
                {
                    "text": f"please review {MR_MANUAL_OWNER}",
                    "ts": MANUAL_TS,
                    "user": "U_COLLEAGUE_POSTER",
                    "type": "message",
                }
            ]
        }
        states = {
            MR_MANUAL_OWNER: MrState(
                url=MR_MANUAL_OWNER,
                merged=False,
                approved=False,
                author_username="factory-bot",
            )
        }

        with patch.object(
            cold_reader,
            "mapping_setting",
            return_value={"gitlab.example.com": ["factory-bot"]},
        ):
            SlackBroadcastsScanner(
                backend=FakeSlack(),
                channels=[CHANNEL],
                fetch_channel_history=_fetcher(history),
                classify_mrs=_classifier(states),
                owner_identities=(),
            ).scan()

        assert ReviewRequestPost.objects.filter(mr_url=MR_MANUAL_OWNER).exists()

    def test_empty_aliases_dispatch_undeclared_author_without_tracking_a_nag(self) -> None:
        history = {
            CHANNEL: [
                {
                    "text": f"please review {MR_MANUAL_COLLEAGUE}",
                    "ts": MANUAL_TS,
                    "user": "U_COLLEAGUE_POSTER",
                    "type": "message",
                }
            ]
        }
        states = {
            MR_MANUAL_COLLEAGUE: MrState(
                url=MR_MANUAL_COLLEAGUE,
                merged=False,
                approved=False,
                author_username="undeclared-credential",
            )
        }

        credential_host = FakeHost(user="undeclared-credential", author="undeclared-credential")
        with patch.object(cold_reader, "mapping_setting", return_value={}):
            assert is_self_authored(MR_MANUAL_COLLEAGUE, credential_host, ()) is True
            signals = SlackBroadcastsScanner(
                backend=FakeSlack(),
                channels=[CHANNEL],
                fetch_channel_history=_fetcher(history),
                classify_mrs=_classifier(states),
                owner_identities=(),
            ).scan()

        assert [signal.kind for signal in signals] == ["slack.review_intent"]
        assert not ReviewRequestPost.objects.filter(mr_url=MR_MANUAL_COLLEAGUE).exists()
