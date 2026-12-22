"""Tests for :class:`SlackBroadcastsScanner` — channel-poll broadcast loop.

The scanner polls one or more configured Slack channels, extracts MR URLs
from each message, classifies the set via an injected classifier, and:

* reacts ``:white_check_mark:`` and skips dispatch when every MR is merged +
    approved;
* reacts ``:eyes:`` and emits one ``slack.review_intent`` signal per open
    MR in the open subset for mixed and all-pending broadcasts;
* persists one :class:`ScannedBroadcast` row per ``(channel, slack_ts)``
    for idempotent re-scans;
* hard-fails with :class:`ConnectChannelBotRestrictedError` on Slack-Connect
    bot-restricted channels until the dual-token write path lands.
"""

import shutil
from dataclasses import dataclass, field
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest
from django.db import OperationalError
from django.test import TestCase

from teatree.backends.gitlab import http_client as gitlab_http
from teatree.core.models import ScannedBroadcast, Session, Task, Ticket
from teatree.core.review import head_provenance
from teatree.core.review.review_taken import ReviewTaken
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.hooks import foreign_mr_cli
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier
from teatree.loop.scanners.slack_broadcasts import ConnectChannelBotRestrictedError, MrState, SlackBroadcastsScanner
from teatree.types import RawAPIDict
from tests._forge_heads import forge_shows
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import disable_on_behalf_gate


@pytest.fixture(autouse=True)
def _gate_off(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    disable_on_behalf_gate(tmp_path_factory, monkeypatch)


@pytest.fixture(autouse=True)
def _repo_public_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # No live ``glab`` visibility probe in the test path.
    monkeypatch.setattr("teatree.core.review.head_provenance.repo_is_internal", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _routed_forge_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitlab_http, "client_for_url", lambda _url: httpx)

    def _resolve(_url: str, *, credential: str) -> ForgeTokenResolution:
        return ForgeTokenResolution(credential, "owner", ForgeTokenState.TOKEN, token=f"routed-{credential}")

    monkeypatch.setattr(
        "teatree.loop.scanners.slack_broadcast_mr_classifier.resolve_url_token",
        _resolve,
    )


CHANNEL = "C0DEMOCHAN1"
TS_A = "1779201000.000100"
TS_B = "1779201499.123456"
MR_MERGED = "https://gitlab.example.com/team/project/-/merge_requests/44"
MR_MERGED_2 = "https://gitlab.example.com/team/project/-/merge_requests/30"
MR_OPEN = "https://gitlab.example.com/team/project/-/merge_requests/48"
MR_OPEN_2 = "https://gitlab.example.com/team/project/-/merge_requests/50"


@dataclass
class FakeMessaging:
    """Minimal MessagingBackend stub recording react calls."""

    user_id: str = "U0DEMOUSER1"
    bot_user_id: str = ""
    react_calls: list[tuple[str, str, str]] = field(default_factory=list)
    react_raises: BaseException | None = None

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        if self.react_raises is not None:
            raise self.react_raises
        self.react_calls.append((channel, ts, emoji))
        return {"ok": True}

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        return self.react(channel=channel, ts=ts, emoji=emoji)

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_reactions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = (channel, ts)
        return {}

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        _ = (channel, text, thread_ts)
        return {}

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        _ = (channel, ts, text)
        return {}

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return ""

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://slack.example/{channel}/p{ts.replace('.', '')}"

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def is_human_user(self, user_id: str) -> bool:
        return user_id not in {"UINTEGRATION", "UAPPUSER"}

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": self.bot_user_id} if self.bot_user_id else {"ok": True}


def _fetcher(messages_by_channel: dict[str, list[RawAPIDict]]):
    def fetch(*, channel: str) -> list[RawAPIDict]:
        return list(messages_by_channel.get(channel, []))

    return fetch


def _classifier(states: dict[str, MrState]):
    def classify(urls):
        return [states[url] for url in urls]

    return classify


def _message(text: str, ts: str) -> RawAPIDict:
    return {"text": text, "ts": ts, "user": "USRG", "type": "message"}


def _message_with_reactions(text: str, ts: str, reactions: list[RawAPIDict]) -> RawAPIDict:
    message = _message(text, ts)
    message["reactions"] = reactions
    return message


USER_SLACK_ID = "U0DEMOUSER1"
COLLEAGUE_SLACK_ID = "UC0LLEAGUE"


def _reviewed_here(*urls: str, merged: bool = False) -> None:
    forge_shows(*urls, approved=True, reviewed_by_factory=True, merged=merged)


class TestHeadlessGitLabBroadcast(TestCase):
    def test_merged_broadcast_with_no_glab(self) -> None:
        allow_slack_channels(CHANNEL)
        with TemporaryDirectory() as empty_path, patch.dict("os.environ", {"PATH": empty_path}):
            assert shutil.which("glab") is None
            backend = FakeMessaging()
            scanner = SlackBroadcastsScanner(
                backend=backend,
                channels=[CHANNEL],
                fetch_channel_history=_fetcher({CHANNEL: [_message(f"please review {MR_MERGED}", TS_A)]}),
                classify_mrs=ForgeMrStateClassifier(),
            )
            with patch("httpx.get") as get:
                request = httpx.Request(
                    "GET", "https://gitlab.example.com/api/v4/projects/team%2Fproject/merge_requests/44"
                )
                body = {"state": "merged", "approved_by": [{"user": {"username": "colleague"}}], "approvals_left": 0}
                get.return_value = httpx.Response(200, json=body, request=request)
                signals = scanner.scan()

        assert signals == []
        assert ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A).classification == (
            ScannedBroadcast.Classification.ALL_MERGED
        )
        assert get.call_args_list[0].args[0].endswith("/projects/team%2Fproject/merge_requests/44")
        assert get.call_args_list[0].kwargs["headers"]["PRIVATE-TOKEN"] == "routed-gitlab_token"


class TestClassificationBehaviour(TestCase):
    def setUp(self) -> None:
        forge_shows(MR_MERGED, MR_MERGED_2, MR_OPEN, MR_OPEN_2, approved=True)

    def test_all_merged_broadcast_reacts_green_check_and_skips_dispatch(self) -> None:
        allow_slack_channels(CHANNEL)
        _reviewed_here(MR_MERGED, MR_MERGED_2, merged=True)
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"please review {MR_MERGED} and {MR_MERGED_2}", TS_A)]}
        states = {
            MR_MERGED: MrState(url=MR_MERGED, merged=True, approved=True),
            MR_MERGED_2: MrState(url=MR_MERGED_2, merged=True, approved=True),
        }
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        signals = scanner.scan()

        assert signals == []
        assert backend.react_calls == [(CHANNEL, TS_A, "white_check_mark")]
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.ALL_MERGED

    def test_open_approved_broadcast_reacts_green_check_once(self) -> None:
        allow_slack_channels(CHANNEL)
        _reviewed_here(MR_OPEN)
        backend = FakeMessaging()
        root = _message(f"please review {MR_OPEN}", TS_A)
        self.enterContext(patch.object(backend, "fetch_message", return_value=root))
        history = {CHANNEL: [root]}
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=True)}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        scanner.scan()
        scanner.scan()

        assert backend.react_calls == [(CHANNEL, TS_A, "white_check_mark")]

    def test_all_pending_broadcast_dispatches_every_url_without_eyes_claim(self) -> None:
        # An open colleague MR queues a reviewer dispatch but posts
        # NO ``:eyes:`` claim reaction at discovery — the claim reaction
        # belongs to review-DONE, never to start.
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"new review thread {MR_OPEN} {MR_OPEN_2}", TS_A)]}
        states = {
            MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False),
            MR_OPEN_2: MrState(url=MR_OPEN_2, merged=False, approved=False),
        }
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        signals = scanner.scan()

        assert [s.kind for s in signals] == ["slack.review_intent", "slack.review_intent"]
        assert {s.payload["mr_url"] for s in signals} == {MR_OPEN, MR_OPEN_2}
        assert {s.payload["trigger"] for s in signals} == {"broadcast"}
        assert backend.react_calls == []
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.PENDING
        assert row.mr_urls == [MR_OPEN, MR_OPEN_2]

    def test_mixed_broadcast_dispatches_only_open_subset_without_eyes_claim(self) -> None:
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"{MR_MERGED} {MR_OPEN}", TS_A)]}
        states = {
            MR_MERGED: MrState(url=MR_MERGED, merged=True, approved=True),
            MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False),
        }
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        signals = scanner.scan()

        assert len(signals) == 1
        assert signals[0].payload["mr_url"] == MR_OPEN
        assert backend.react_calls == []


class TestSkipsEyesOnOwnMrBroadcasts(TestCase):
    """Own-author MR broadcasts must not get the ``:eyes:`` review reaction.

    The ``:eyes:`` reaction signals "I'm looking at this colleague's MR". On a
    broadcast whose every open MR is authored by the current user it is
    meaningless noise the user has to remove by hand. The scanner skips both
    the reaction and the reviewer-dispatch signals when ``current_gitlab_username``
    matches the author of every open MR in the broadcast (sibling of the
    review-sweep own-author exclusion). BINDING
    ``feedback_no_eyes_react_on_own_mr_broadcasts``.
    """

    def test_sole_own_mr_broadcast_skips_eyes_and_dispatch(self) -> None:
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"please review {MR_OPEN}", TS_A)]}
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False, author_username="me")}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
            current_gitlab_username="me",
        )

        signals = scanner.scan()

        assert signals == []
        assert backend.react_calls == []
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.PENDING

    def test_colleague_mr_broadcast_dispatches_without_eyes_claim(self) -> None:
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"please review {MR_OPEN}", TS_A)]}
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False, author_username="colleague")}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
            current_gitlab_username="me",
        )

        signals = scanner.scan()

        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]
        # A colleague MR is dispatched but NOT :eyes:-claimed at
        # discovery — the claim reaction is review-DONE-only.
        assert backend.react_calls == []

    def test_mixed_authorship_open_subset_dispatches_without_eyes_claim(self) -> None:
        # One own MR + one colleague MR open in the same broadcast: a
        # colleague MR still needs review, so the broadcast is not "all mine"
        # and the dispatch for the colleague's MR must fire — with no :eyes:
        # claim reaction at discovery.
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"{MR_OPEN} {MR_OPEN_2}", TS_A)]}
        states = {
            MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False, author_username="me"),
            MR_OPEN_2: MrState(url=MR_OPEN_2, merged=False, approved=False, author_username="colleague"),
        }
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
            current_gitlab_username="me",
        )

        signals = scanner.scan()

        assert {s.payload["mr_url"] for s in signals} == {MR_OPEN, MR_OPEN_2}
        assert backend.react_calls == []


class TestOwnerAliasesAndNoAuthorFlag(TestCase):
    """Own-author exclusion reads the owner's aliases; a colleague's broadcast carries no author-trust flag."""

    def test_an_owner_alias_other_than_the_current_username_skips_eyes(self) -> None:
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"please review {MR_OPEN}", TS_A)]}
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False, author_username="alice.example")}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
            current_gitlab_username="me",
        )

        with patch(
            "teatree.core.self_forge_identities._configured_aliases",
            return_value=("Alice.Example",),
        ):
            signals = scanner.scan()

        assert signals == []
        assert backend.react_calls == []

    def test_an_author_in_no_list_on_a_public_repository_is_reviewed_like_any_colleague(self) -> None:
        history = {CHANNEL: [_message(f"please review {MR_OPEN}", TS_A)]}
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False, author_username="someone-in-no-list")}
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
            current_gitlab_username="me",
        )

        signals = scanner.scan()

        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]
        assert "adversarial" not in signals[0].payload
        assert "requires_human_authorization" not in signals[0].payload


class TestPrivateRepoBroadcastOwnership(TestCase):
    def test_colleague_mr_is_reviewed_as_a_colleague(self) -> None:
        state = MrState(url=MR_OPEN, merged=False, approved=False, author_username="colleague")
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [_message(f"please review {MR_OPEN}", TS_A)]}),
            classify_mrs=_classifier({MR_OPEN: state}),
            current_gitlab_username="me",
        )

        with patch.object(head_provenance, "repo_is_internal", return_value=True):
            signals = scanner.scan()

        assert [signal.kind for signal in signals] == ["slack.review_intent"]
        assert signals[0].payload["mr_url"] == MR_OPEN

    def test_owner_alias_is_skipped_on_private_and_public_repos(self) -> None:
        state = MrState(url=MR_OPEN, merged=False, approved=False, author_username="OWNER.ALIAS")
        for internal, ts, text in (
            (True, TS_A, f"<@{USER_SLACK_ID}> {MR_OPEN}"),
            (False, TS_B, f"please review {MR_OPEN}"),
        ):
            with self.subTest(internal=internal):
                scanner = SlackBroadcastsScanner(
                    backend=FakeMessaging(),
                    channels=[CHANNEL],
                    fetch_channel_history=_fetcher({CHANNEL: [_message(text, ts)]}),
                    classify_mrs=_classifier({MR_OPEN: state}),
                    current_gitlab_username="me",
                    owner_identities=("Owner.Alias",),
                )

                with patch.object(head_provenance, "repo_is_internal", return_value=internal):
                    assert scanner.scan() == []

    def test_declared_bot_is_skipped_only_on_its_own_host(self) -> None:
        state = MrState(url=MR_OPEN, merged=False, approved=False, author_username="OWNERBOT")
        for declared_host, ts, expected_kinds in (
            ("gitlab.example.com", TS_A, []),
            ("other.example.com", TS_B, ["slack.review_intent"]),
        ):
            with self.subTest(declared_host=declared_host):
                scanner = SlackBroadcastsScanner(
                    backend=FakeMessaging(),
                    channels=[CHANNEL],
                    fetch_channel_history=_fetcher({CHANNEL: [_message(f"please review {MR_OPEN}", ts)]}),
                    classify_mrs=_classifier({MR_OPEN: state}),
                    current_gitlab_username="me",
                )

                with (
                    patch.object(head_provenance, "repo_is_internal", return_value=True),
                    patch.object(
                        foreign_mr_cli,
                        "declared_self_identities_raw",
                        side_effect=lambda host, own_host=declared_host: ("OwnerBot",) if host == own_host else (),
                    ),
                ):
                    signals = scanner.scan()

                assert [signal.kind for signal in signals] == expected_kinds


class TestSkipsBroadcastsAlreadyEyesReactedByColleague(TestCase):
    """A broadcast already :eyes:-reacted by a colleague must not be dispatched.

    Standing user rule: never dispatch a review of an MR/PR carrying a
    :eyes: reaction from someone other than the user — that reaction is the
    colleague's claim on the review. The override is an explicit
    ``<@user_slack_id>`` mention: the user naming the MR re-opens dispatch.
    """

    def _scanner(self, history: dict[str, list[RawAPIDict]]) -> SlackBroadcastsScanner:
        return SlackBroadcastsScanner(
            backend=FakeMessaging(user_id=USER_SLACK_ID),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )

    def test_colleague_eyes_reaction_skips_react_and_dispatch(self) -> None:
        message = _message_with_reactions(
            f"please review {MR_OPEN}",
            TS_A,
            [{"name": "eyes", "users": [COLLEAGUE_SLACK_ID], "count": 1}],
        )
        scanner = self._scanner({CHANNEL: [message]})

        signals = scanner.scan()

        assert signals == []
        assert scanner.backend.react_calls == []
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.PENDING

    def test_own_eyes_reaction_does_not_count_as_a_colleague_claim(self) -> None:
        message = _message_with_reactions(
            f"please review {MR_OPEN}",
            TS_A,
            [{"name": "eyes", "users": [USER_SLACK_ID], "count": 1}],
        )
        scanner = self._scanner({CHANNEL: [message]})

        signals = scanner.scan()

        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]
        # No discovery-time claim reaction.
        assert scanner.backend.react_calls == []

    def test_any_colleague_reaction_stops_dispatch(self) -> None:
        # A colleague reacting with ANY emoji is a sign they took the review.
        message = _message_with_reactions(
            f"please review {MR_OPEN}",
            TS_A,
            [{"name": "thumbsup", "users": [COLLEAGUE_SLACK_ID], "count": 1}],
        )
        scanner = self._scanner({CHANNEL: [message]})

        signals = scanner.scan()

        assert signals == []
        assert scanner.backend.react_calls == []

    def test_no_user_id_configured_cannot_be_overridden_by_mention(self) -> None:
        message = _message_with_reactions(
            f"<@{USER_SLACK_ID}> please review {MR_OPEN}",
            TS_A,
            [{"name": "eyes", "users": [COLLEAGUE_SLACK_ID], "count": 1}],
        )
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(user_id=""),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )

        signals = scanner.scan()

        assert signals == []
        assert scanner.backend.react_calls == []

    def test_user_mention_overrides_colleague_eyes_reaction(self) -> None:
        message = _message_with_reactions(
            f"<@{USER_SLACK_ID}> please review {MR_OPEN}",
            TS_A,
            [{"name": "eyes", "users": [COLLEAGUE_SLACK_ID], "count": 1}],
        )
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(user_id=USER_SLACK_ID),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )

        signals = scanner.scan()

        assert {s.kind for s in signals} == {"slack.review_intent"}
        assert {s.payload["mr_url"] for s in signals} == {MR_OPEN}
        # The user mention re-opens dispatch, but still no discovery-time
        # claim reaction.
        assert scanner.backend.react_calls == []


class TestIdempotency(TestCase):
    def setUp(self) -> None:
        forge_shows(MR_MERGED, MR_MERGED_2, MR_OPEN, MR_OPEN_2, approved=True)

    def _pending_scanner(self, backend: FakeMessaging) -> SlackBroadcastsScanner:
        return SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [_message(f"{MR_OPEN}", TS_A)]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )

    def test_rescan_reuses_the_single_ledger_row(self) -> None:
        backend = FakeMessaging()
        scanner = self._pending_scanner(backend)

        scanner.scan()
        scanner.scan()

        # No discovery-time claim reaction on either scan.
        assert backend.react_calls == []
        assert ScannedBroadcast.objects.filter(channel=CHANNEL, slack_ts=TS_A).count() == 1

    def test_rescan_re_emits_while_no_reviewer_task_covers_the_row(self) -> None:
        """The ledger is the dedup key, not the emission gate.

        A dispatch lost before a reviewer task existed — dead worker, exhausted
        budget, a stopped review loop — would otherwise make this review
        permanently unreachable. Duplicate work is prevented downstream, where
        ``persist_agent_actions`` reuses the open reviewing Task.
        """
        scanner = self._pending_scanner(FakeMessaging())

        first = scanner.scan()
        second = scanner.scan()

        assert len(first) == 1
        assert [signal.payload["mr_url"] for signal in second] == [MR_OPEN]

    def test_rescan_stops_emitting_once_a_reviewer_task_covers_the_row(self) -> None:
        scanner = self._pending_scanner(FakeMessaging())
        scanner.scan()
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        ticket = Ticket.objects.create(issue_url=MR_OPEN, role=Ticket.Role.REVIEWER)
        session = Session.objects.create(ticket=ticket, agent_id="t3:reviewer")
        row.attach_reviewer_task(str(Task.objects.create(ticket=ticket, session=session, phase="reviewing").pk))

        assert scanner.scan() == []

    def test_pending_to_all_merged_reclassifies_and_reacts_green(self) -> None:
        allow_slack_channels(CHANNEL)
        _reviewed_here(MR_OPEN)
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"{MR_OPEN}", TS_A)]}
        pending_states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}
        merged_states = {MR_OPEN: MrState(url=MR_OPEN, merged=True, approved=True)}

        pending_scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(pending_states),
        )
        pending_scanner.scan()

        forge_shows(MR_OPEN, approved=True, merged=True)
        merged_scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(merged_states),
        )
        signals = merged_scanner.scan()

        assert signals == []
        # No :eyes: claim on the pending scan; the all-merged
        # reclassification posts the :white_check_mark: outcome reaction.
        assert backend.react_calls == [(CHANNEL, TS_A, "white_check_mark")]
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.ALL_MERGED
        assert row.reclassified_at is not None


class TestConnectChannelHardFail(TestCase):
    def setUp(self) -> None:
        forge_shows(MR_MERGED, MR_MERGED_2, MR_OPEN, MR_OPEN_2, approved=True)

    def test_connect_channel_bot_restricted_hard_fails(self) -> None:
        allow_slack_channels(CHANNEL)
        _reviewed_here(MR_MERGED, merged=True)
        # The only reaction the scanner posts now is the all-merged
        # :white_check_mark: outcome reaction; a Connect-restricted channel
        # rejecting it must still hard-fail loudly.
        backend = FakeMessaging(react_raises=RuntimeError("Slack API not_in_channel"))
        history = {CHANNEL: [_message(f"{MR_MERGED}", TS_A)]}
        states = {MR_MERGED: MrState(url=MR_MERGED, merged=True, approved=True)}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        with pytest.raises(ConnectChannelBotRestrictedError) as exc_info:
            scanner.scan()

        assert exc_info.value.channel == CHANNEL


class TestNoiseHandling(TestCase):
    def test_messages_without_mr_urls_are_ignored(self) -> None:
        backend = FakeMessaging()
        history = {
            CHANNEL: [
                _message("good morning team", TS_A),
                _message(f"and another {MR_OPEN}", TS_B),
            ],
        }
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        signals = scanner.scan()

        assert len(signals) == 1
        assert signals[0].payload["mr_url"] == MR_OPEN
        assert backend.react_calls == []
        assert ScannedBroadcast.objects.count() == 1


class TestForgeMrStateClassifierUsesProjectEndpoint:
    def test_gitlab_classifier_uses_explicit_project_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        url = "https://gitlab.example.com/team/project/-/merge_requests/51"
        seen: list[tuple[str, dict[str, str]]] = []

        def get(endpoint: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
            seen.append((endpoint, headers))
            body = {"state": "merged", "approved_by": [{"user": {"username": "colleague"}}], "approvals_left": 0}
            return httpx.Response(200, json=body, request=httpx.Request("GET", endpoint))

        monkeypatch.setattr("httpx.get", get)
        monkeypatch.setattr(
            "teatree.backends.gitlab.overlay_api.overlay_gitlab_base_url",
            lambda _name: "https://gitlab.example.com/api/v4",
        )
        [state] = ForgeMrStateClassifier()([url])
        assert (state.merged, state.approved) == (True, True)
        endpoint = "https://gitlab.example.com/api/v4/projects/team%2Fproject/merge_requests/51"
        token = {"PRIVATE-TOKEN": "routed-gitlab_token"}
        assert seen == [(endpoint, token), (f"{endpoint}/approvals", token)]


class TestClassifierReadsAuthorUsername:
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"state": "opened", "upvotes": 0, "author": {"username": "me"}}, "me"),
            ({"state": "opened", "upvotes": 0}, ""),
        ],
    )
    def test_gitlab_author(self, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object], expected: str) -> None:
        url = "https://gitlab.example.com/team/project/-/merge_requests/51"
        monkeypatch.setattr(
            "httpx.get",
            lambda endpoint, **_kw: httpx.Response(200, json=payload, request=httpx.Request("GET", endpoint)),
        )
        [state] = ForgeMrStateClassifier()([url])
        assert state.author_username == expected
        assert state.merged is False


class TestScannerSkipsOnMissingMigration(TestCase):
    """Scanner skips gracefully when core migration 0028 hasn't been run.

    Without the ``teatree_scanned_broadcast`` table the first
    ``ScannedBroadcast.record`` raises a missing-relation error
    (sqlite ``OperationalError``, Postgres ``ProgrammingError``).
    Sibling pattern lives in :class:`IncomingEventsScanner` — both
    detect that class and degrade to a quiet info log so the rest of
    the scanner registry keeps running.
    """

    def test_scanner_returns_empty_when_scannedbroadcast_table_missing(self) -> None:
        backend = FakeMessaging()
        history = {CHANNEL: [_message(f"{MR_OPEN}", TS_A)]}
        states = {MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}
        scanner = SlackBroadcastsScanner(
            backend=backend,
            channels=[CHANNEL],
            fetch_channel_history=_fetcher(history),
            classify_mrs=_classifier(states),
        )

        with patch.object(
            ScannedBroadcast,
            "record",
            side_effect=OperationalError("no such table: teatree_scanned_broadcast"),
        ):
            signals = scanner.scan()

        # Graceful skip: no signals, no crash, no react attempt (DB write
        # fails before any side effect lands).
        assert signals == []
        assert backend.react_calls == []


BOT_SLACK_ID = "UB0TSELF"


class TestColleagueClaimsStopDispatch(TestCase):
    """A colleague's reaction, thread reply, forge note or approval stops the dispatch.

    Both directions: the owner's and the bot's OWN reactions and replies never count,
    and a forge probe that cannot answer defers the dispatch rather than duplicating.
    """

    def _scan(
        self,
        message: RawAPIDict,
        *,
        bot_user_id: str = "",
        review_taken=None,
    ) -> tuple[list, SlackBroadcastsScanner]:
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(user_id=USER_SLACK_ID, bot_user_id=bot_user_id),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
            review_taken=review_taken,
        )
        return scanner.scan(), scanner

    def test_owner_reaction_does_not_stop_dispatch(self) -> None:
        reactions = [{"name": "thumbsup", "users": [USER_SLACK_ID], "count": 1}]
        message = _message_with_reactions(f"please review {MR_OPEN}", TS_A, reactions)
        signals, _ = self._scan(message)
        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]

    def test_bot_own_reaction_does_not_stop_dispatch(self) -> None:
        # The factory's own review-DONE reactions land under the bot in an internal channel.
        reactions = [{"name": "eyes", "users": [BOT_SLACK_ID], "count": 1}]
        message = _message_with_reactions(f"please review {MR_OPEN}", TS_A, reactions)
        signals, _ = self._scan(message, bot_user_id=BOT_SLACK_ID)
        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]

    def test_colleague_thread_reply_stops_dispatch(self) -> None:
        message = _message(f"please review {MR_OPEN}", TS_A)
        message["reply_count"] = 1
        message["reply_users"] = [COLLEAGUE_SLACK_ID]
        signals, scanner = self._scan(message)
        assert signals == []
        assert scanner.backend.react_calls == []

    def test_own_thread_reply_does_not_stop_dispatch(self) -> None:
        message = _message(f"please review {MR_OPEN}", TS_A)
        message["reply_count"] = 2
        message["reply_users"] = [USER_SLACK_ID, BOT_SLACK_ID]
        message["reply_users_count"] = 2
        signals, _ = self._scan(message, bot_user_id=BOT_SLACK_ID)
        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]

    def test_forge_taken_marks_row_taken_and_skips_dispatch(self) -> None:
        message = _message(f"please review {MR_OPEN}", TS_A)
        signals, _ = self._scan(message, review_taken=lambda _url: ReviewTaken.TAKEN)
        assert signals == []
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.TAKEN
        assert row.manually_classified is True
        assert row.awaiting_reviewer_dispatch is False

    def test_forge_unknown_skips_dispatch_and_keeps_row_awaiting(self) -> None:
        message = _message(f"please review {MR_OPEN}", TS_A)
        signals, _ = self._scan(message, review_taken=lambda _url: ReviewTaken.UNKNOWN)
        assert signals == []
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.PENDING
        assert row.awaiting_reviewer_dispatch is True

    def test_forge_free_dispatches(self) -> None:
        message = _message(f"please review {MR_OPEN}", TS_A)
        signals, _ = self._scan(message, review_taken=lambda _url: ReviewTaken.FREE)
        assert [s.payload["mr_url"] for s in signals] == [MR_OPEN]

    def test_owner_mention_overrides_forge_taken(self) -> None:
        message = _message(f"<@{USER_SLACK_ID}> please review {MR_OPEN}", TS_A)
        signals, _ = self._scan(message, review_taken=lambda _url: ReviewTaken.TAKEN)
        assert MR_OPEN in {s.payload["mr_url"] for s in signals if s.kind == "slack.review_intent"}


class TestUserIdIntegrationDoesNotClaim(TestCase):
    def test_an_integration_reaction_keeps_the_review_available(self) -> None:
        message = _message_with_reactions(
            f"please review {MR_OPEN}", TS_A, [{"name": "eyes", "users": ["UINTEGRATION"], "count": 1}]
        )
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )
        assert [signal.payload["mr_url"] for signal in scanner.scan()] == [MR_OPEN]

    def test_an_integration_reply_keeps_the_review_available(self) -> None:
        message = _message(f"please review {MR_OPEN}", TS_A)
        message.update(reply_count=1, reply_users=["UINTEGRATION"], reply_users_count=1)
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )
        assert [signal.payload["mr_url"] for signal in scanner.scan()] == [MR_OPEN]


class TestIncompleteBotReactionDefers(TestCase):
    def test_the_next_complete_read_can_dispatch_without_fabricating_a_claim(self) -> None:
        reaction = {"name": "eyes", "users": ["UINTEGRATION"], "count": 2}
        message = _message_with_reactions(f"please review {MR_OPEN}", TS_A, [reaction])
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )
        assert scanner.scan() == []
        row = ScannedBroadcast.objects.get(channel=CHANNEL, slack_ts=TS_A)
        assert row.classification == ScannedBroadcast.Classification.PENDING
        assert row.manually_classified is False
        reaction["count"] = 1
        assert [signal.payload["mr_url"] for signal in scanner.scan()] == [MR_OPEN]

    def test_a_direct_request_still_overrides_an_incomplete_claim_read(self) -> None:
        message = _message_with_reactions(
            f"<@{USER_SLACK_ID}> please review {MR_OPEN}",
            TS_A,
            [{"name": "eyes", "users": ["UINTEGRATION"], "count": 2}],
        )
        message.update(reply_count=7, reply_users=["UINTEGRATION"], reply_users_count=2)
        scanner = SlackBroadcastsScanner(
            backend=FakeMessaging(user_id=USER_SLACK_ID),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: [message]}),
            classify_mrs=_classifier({MR_OPEN: MrState(url=MR_OPEN, merged=False, approved=False)}),
        )
        assert any(signal.payload["mr_url"] == MR_OPEN for signal in scanner.scan())


class TestAChannelPass(TestCase):
    """A channel's pass says whether it read every post it was handed, and which of them failed."""

    def _scanner(self, *messages: RawAPIDict) -> SlackBroadcastsScanner:
        return SlackBroadcastsScanner(
            backend=FakeMessaging(),
            channels=[CHANNEL],
            fetch_channel_history=_fetcher({CHANNEL: list(messages)}),
            classify_mrs=_classifier({}),
        )

    def test_a_pass_that_read_every_post_reads_through_with_none_failed(self) -> None:
        scanner = self._scanner(_message("good morning", TS_B), _message("lunch?", TS_A))
        scanner.scan()

        assert (scanner.read_through(CHANNEL), scanner.failed_posts(CHANNEL)) == (True, frozenset())

    def test_a_post_that_failed_is_named_and_the_pass_still_reads_through(self) -> None:
        scanner = self._scanner(_message("good morning", TS_A))
        with patch.object(SlackBroadcastsScanner, "_handle_message", side_effect=RuntimeError("boom")):
            scanner.scan()

        assert (scanner.read_through(CHANNEL), scanner.failed_posts(CHANNEL)) == (True, frozenset({TS_A}))

    def test_a_pass_the_deadline_cut_does_not_read_through(self) -> None:
        scanner = self._scanner(_message("good morning", TS_B), _message("lunch?", TS_A))
        with patch("teatree.loop.scanners.slack_broadcasts.scan_deadline_near", return_value=True):
            scanner.scan()

        assert not scanner.read_through(CHANNEL)

    def test_a_channel_no_pass_read_has_not_been_read_through(self) -> None:
        assert not self._scanner(_message("good morning", TS_A)).read_through(CHANNEL)
