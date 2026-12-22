import datetime as dt
import itertools
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.colleague_review import review_nag_mention
from teatree.colleague_review.review_nag_mention import review_group_mention
from teatree.colleague_review.review_ping import MentionlessPingError, mentioned_ids, require_mention
from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import ReviewRequestPost
from teatree.core.review.review_pause import PauseState
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from tests._fake_gitlab_merge_request import AFTER_PUSH, FakeMergeRequest, ForgeHostOf, colleague_note
from tests._fake_slack_directory import BOT_AUTH, owner_is, resolve_in, slack_member
from tests._review_group import FALLBACK_GROUP_ID, REVIEW_CHANNEL_ID, REVIEW_GROUP_HANDLE, review_group_settings

# A review channel the review group does not cover.
_OUTSIDE_CHANNEL = "C0OUTSIDE"

_CHANNEL = REVIEW_CHANNEL_ID
_THREAD = "1790000000.000100"
_NOW = dt.datetime(2026, 10, 6, 12, tzinfo=dt.UTC)
_GROUP = f"<!subteam^{FALLBACK_GROUP_ID}>"
_ASK = "could you please have another look? :pray:"
_MR_A = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_MR_B = "https://gitlab.com/example-group/example-product/-/merge_requests/13"
# Never readable: a request the ping must not read at all.
_MR_C = "https://gitlab.com/example-group/example-product/-/merge_requests/14"


class _Slack:
    def __init__(self) -> None:
        self.slack_ids = {"a-colleague": "UCOLLA001", "b-colleague": "UCOLLB001", "the-owner-personal": "UOWNER001"}
        self.members: list[RawAPIDict] = []
        self.thread: list[RawAPIDict] = [{"text": "Please review", "user": "UOWNER001"}]
        self.group_id = ""

    def resolve_usergroup_id(self, _handle: str) -> str:
        return self.group_id

    def directory(self) -> list[RawAPIDict]:
        return [slack_member(slack_id, handle) for handle, slack_id in self.slack_ids.items()] + self.members

    def auth_test(self) -> RawAPIDict:
        return BOT_AUTH

    def fetch_thread_replies(self, **_: object) -> list[RawAPIDict]:
        return self.thread

    def resolve_unique_active_user_id(self, handle: str) -> str:
        return resolve_in(self.directory, handle)


def _note_by(**author: str) -> RawAPIDict:
    return {"notes": [{"author": author, "created_at": AFTER_PUSH, "system": False}]}


class _NagPingCase(TestCase):
    def setUp(self) -> None:
        review_nag_mention._group_id.cache_clear()
        self.enterContext(review_group_settings())
        guard = "teatree.core.gates.review_request_guard"
        target = GuardTarget(channel_id=_CHANNEL, channel_name="review", token="")
        self.enterContext(patch(f"{guard}.resolve_guard_target", return_value=target))
        self.enterContext(patch(f"{guard}.reconcile_out_of_band", return_value=ReconcileResult(ReconcileStatus.ABSENT)))
        self.egress: MagicMock = self.enterContext(patch("teatree.loop.scanners.review_nag.OnBehalfSlackEgress"))
        self.egress.return_value.post.return_value = {"ok": True, "ts": "reply.1"}
        self.merge_requests = {_MR_A: FakeMergeRequest(_MR_A, threads=[]), _MR_B: FakeMergeRequest(_MR_B, threads=[])}
        self.enterContext(patch("teatree.source_activity.actors.declared_identities_for_url", return_value=()))
        self.enterContext(owner_is("UOWNER001"))
        self.slack = _Slack()
        ticks = itertools.count(step=1000.0)
        self.enterContext(patch("teatree.colleague_review.review_ping.time.monotonic", side_effect=lambda: next(ticks)))

    def _post(self, url: str = _MR_A, **fields: object) -> ReviewRequestPost:
        defaults: dict[str, object] = {
            "overlay": FACTORY_OVERLAY,
            "slack_channel_id": _CHANNEL,
            "slack_thread_ts": _THREAD,
        }
        return ReviewRequestPost.objects.create(mr_url=url, **{**defaults, **fields})

    def _nag(self, post: ReviewRequestPost) -> ScanSignal | None:
        scanner = ReviewNagScanner(
            messaging=self.slack,
            host=ForgeHostOf(lambda: self.merge_requests[post.mr_url]),
            overlay_name=FACTORY_OVERLAY,
            identities=("the-owner",),
        )
        return scanner._post_reask(post, self.slack, _NOW, dt.timedelta(days=1))

    def _scan_the_nag(self) -> list[str]:
        host = MagicMock()
        host.get_pr_author.return_value = self.merge_requests[_MR_A].author
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        host.fetch_pr_draft_state.return_value = DraftState.NOT_DRAFT
        host.get_mr_approvals.return_value = {
            "approvals_left": 1,
            "approved_by": [],
            "count": 0,
            "unresolved_resolvable": 0,
        }
        host.list_pr_review_activity.return_value = []
        scanner = ReviewNagScanner(
            messaging=self.slack,
            host=host,
            overlay_name=FACTORY_OVERLAY,
            identities=("the-owner",),
            requester_slack_id="UOWNER001",
            now=_NOW,
        )
        nag = "teatree.loop.scanners.review_nag"
        with (
            patch(f"{nag}._is_self_authored", return_value=True),
            patch(f"{nag}.mr_url_is_reviewed_by_factory", return_value=False),
            patch("teatree.loop.scanners.review_nag_pause.read_pause_state", return_value=PauseState.NOT_PAUSED),
        ):
            return [signal.kind for signal in scanner.scan()]

    def _nag_text(self, *urls: str) -> str:
        ReviewRequestPost.objects.all().delete()
        posts = [self._post(url) for url in urls or (_MR_A,)]
        self._nag(posts[0])
        return self.egress.return_value.post.call_args.kwargs["text"]


class TestTheReviewNagNamesWhoEngagedElseTheGroup(_NagPingCase):
    """A reaction, a reply or a forge review makes that person the one pinged; nobody engaged, the group."""

    def test_nobody_engaged_pings_the_review_group(self) -> None:
        assert self._nag_text() == f"{_GROUP} :pray:"

    def test_a_colleague_who_replied_in_the_thread_is_named_instead_of_the_group(self) -> None:
        self.slack.members = [slack_member("UREPLIER1", "a-replier")]
        self.slack.thread.append({"text": "looking", "user": "UREPLIER1"})

        assert self._nag_text() == f"<@UREPLIER1> {_ASK.removesuffix(' :pray:')}"

    def test_a_colleague_who_only_reacted_is_named_instead_of_the_group(self) -> None:
        self.slack.members = [slack_member("UREACTOR1", "a-reactor")]
        self.slack.thread[0]["reactions"] = [{"name": "eyes", "users": ["UOWNER001", "UREACTOR1"]}]

        assert self._nag_text() == f"<@UREACTOR1> {_ASK.removesuffix(' :pray:')}"

    def test_a_colleague_who_commented_on_gitlab_is_named_instead_of_the_group(self) -> None:
        self.merge_requests[_MR_A].threads = [colleague_note()]

        assert self._nag_text() == f"<@UCOLLA001> {_ASK.removesuffix(' :pray:')}"

    def test_a_requested_reviewer_who_has_not_engaged_is_not_named(self) -> None:
        self.merge_requests[_MR_A].reviewers = ["b-colleague"]

        assert self._nag_text() == f"{_GROUP} :pray:"

    def test_a_colleague_reaction_no_longer_holds_the_reminder_it_names_them(self) -> None:
        post = self._post()
        self.slack.members = [slack_member("UREACTOR1", "a-reactor")]
        cases = {
            "only the owner reacted": (["UOWNER001"], f"{_GROUP} :pray:"),
            "a colleague reacted": (["UOWNER001", "UREACTOR1"], "<@UREACTOR1> could you please have another look?"),
        }
        for case, (users, text) in cases.items():
            with self.subTest(case=case):
                ReviewRequestPost.objects.filter(pk=post.pk).update(last_nag_at=None, nag_count=0)
                self.slack.thread[0]["reactions"] = [{"name": "eyes", "users": users}]
                self.egress.return_value.post.reset_mock()

                assert self._scan_the_nag() == ["review_nag.ping"]
                assert self.egress.return_value.post.call_args.kwargs["text"] == text

    def test_the_group_comes_from_the_handle_it_resolves_to(self) -> None:
        self.slack.group_id = "S0RESOLVED"
        review_nag_mention._group_id.cache_clear()

        assert self._nag_text() == "<!subteam^S0RESOLVED> :pray:"

    def test_a_thread_outside_the_crew_channel_with_nobody_engaged_names_no_group_and_posts_nothing(self) -> None:
        post = self._post(slack_channel_id=_OUTSIDE_CHANNEL)

        signal = self._nag(post)

        assert signal is not None
        assert signal.kind == "review_nag.mention_held"
        self.egress.return_value.post.assert_not_called()

    def test_a_colleague_who_engaged_in_a_thread_outside_the_crew_channel_is_still_named(self) -> None:
        post = self._post(slack_channel_id=_OUTSIDE_CHANNEL)
        self.merge_requests[_MR_A].threads = [colleague_note()]

        self._nag(post)

        assert self.egress.return_value.post.call_args.kwargs["text"] == f"<@UCOLLA001> {_ASK.removesuffix(' :pray:')}"

    def test_a_ping_with_nobody_to_mention_is_refused_before_the_claim(self) -> None:
        post = self._post()
        with review_group_settings(fallback=""):
            signal = self._nag(post)

        assert signal is not None
        assert signal.kind == "review_nag.mentionless"
        self.egress.return_value.post.assert_not_called()
        post.refresh_from_db()
        assert (post.nag_count, post.last_nag_at) == (0, None)


class TestTheReviewGroupMention:
    @pytest.mark.parametrize(
        ("configured", "overlay", "resolved", "mention"),
        [
            (FALLBACK_GROUP_ID, FACTORY_OVERLAY, "", f"<!subteam^{FALLBACK_GROUP_ID}>"),
            (FALLBACK_GROUP_ID, FACTORY_OVERLAY, "S0RESOLVED", "<!subteam^S0RESOLVED>"),
            ("U0OWNER", FACTORY_OVERLAY, "", "<@U0OWNER>"),
            ("W0ENTERPRISE", FACTORY_OVERLAY, "", "<@W0ENTERPRISE>"),
            (REVIEW_GROUP_HANDLE, FACTORY_OVERLAY, "", ""),
            ("", FACTORY_OVERLAY, "", ""),
            (FALLBACK_GROUP_ID, "another-overlay", "S0RESOLVED", ""),
        ],
    )
    def test_renders_a_group_or_a_user_and_nothing_else(
        self, configured: str, overlay: str, resolved: str, mention: str
    ) -> None:
        review_nag_mention._group_id.cache_clear()
        slack = _Slack()
        with (
            review_group_settings(fallback=configured),
            patch.object(slack, "resolve_usergroup_id", return_value=resolved) as lookup,
        ):
            assert review_group_mention(overlay, slack, _CHANNEL) == mention
        if overlay == FACTORY_OVERLAY:
            lookup.assert_called_once_with(REVIEW_GROUP_HANDLE)
        else:
            lookup.assert_not_called()

    def test_no_group_is_named_in_a_channel_the_group_does_not_review_in(self) -> None:
        review_nag_mention._group_id.cache_clear()
        slack = _Slack()
        with patch.object(slack, "resolve_usergroup_id", return_value="S0RESOLVED") as lookup:
            assert review_group_mention(FACTORY_OVERLAY, slack, _OUTSIDE_CHANNEL) == ""
        lookup.assert_not_called()

    def test_interleaved_backends_are_each_looked_up_once_per_tick(self) -> None:
        review_nag_mention._group_id.cache_clear()
        first, second = _Slack(), _Slack()
        with (
            review_group_settings(),
            patch.object(review_nag_mention.time, "monotonic", return_value=1000.0),
            patch.object(first, "resolve_usergroup_id", return_value="") as first_lookup,
            patch.object(second, "resolve_usergroup_id", return_value="") as second_lookup,
        ):
            for backend in (first, second, first, second):
                review_group_mention(FACTORY_OVERLAY, backend, _CHANNEL)

        assert (first_lookup.call_count, second_lookup.call_count) == (1, 1)


class TestAMentionIsRecognised:
    @pytest.mark.parametrize(
        ("text", "ids"),
        [
            ("<@UCOLLA001> hi", {"UCOLLA001"}),
            ("<@UCOLLA001|ana> hi", {"UCOLLA001"}),
            ("<!subteam^S1> hi", {"S1"}),
            ("<!subteam^S1|@engineers> hi", {"S1"}),
        ],
    )
    def test_with_or_without_a_label(self, text: str, ids: set[str]) -> None:
        assert require_mention(text) == text
        assert mentioned_ids(text) == ids

    def test_a_ping_that_mentions_nobody_is_refused(self) -> None:
        with pytest.raises(MentionlessPingError):
            require_mention("could you please have another look? :pray:")
