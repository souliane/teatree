import datetime as dt
import itertools
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.backends.slack.token_validation import SlackTokenMissingError
from teatree.backends.slack.web_reads import resolve_unique_active_user_id
from teatree.colleague_review import review_nag_mention
from teatree.colleague_review.review_rerequest import ReviewReRequestScanner
from teatree.core.models import ReviewRequestPost, ReviewVerdict, Ticket
from teatree.core.models.ticket_start_record import refuse_start_forever
from teatree.core.review.review_pause import PauseState
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.types import RawAPIDict
from tests._fake_gitlab_merge_request import (
    AFTER_PUSH,
    BEFORE_PUSH,
    HEAD,
    PUSHED_AT,
    FakeMergeRequest,
    ForgeHostOf,
    approval,
    colleague_note,
)
from tests._fake_slack_directory import BOT_AUTH, BOT_BOT_ID, BOT_ID, owner_is, slack_member
from tests._review_group import (
    FALLBACK_GROUP_ID,
    REVIEW_CHANNEL_ID,
    REVIEW_GROUP_HANDLE,
    REVIEW_REQUEST_MENTION,
    review_group_settings,
    review_request_mention,
)
from tests.factories import clean_review_at, our_merge_request_at

pytestmark = pytest.mark.usefixtures("factory_scene")

_GROUP = f"<!subteam^{FALLBACK_GROUP_ID}>"
# A review channel the review group does not cover.
_OUTSIDE_CHANNEL = "C0OUTSIDE"

_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/47"
_BILLINGAPI_MR = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/152"


_SLACK_IDS = {"a-colleague": "UCOLLEAG1"}
_ADDRESSED = "add2e55ed" + HEAD[9:]
_REASKED = f"<@UCOLLEAG1> could you please have another look? Comments addressed in {HEAD[:8]}."


class _Thread:
    def __init__(self) -> None:
        self.replies: list[RawAPIDict] = [{"text": "Please review", "user": "UOWNER001"}]
        self.posted: list[str] = []
        self.slack_ids = dict(_SLACK_IDS)
        self.members: list[RawAPIDict] = []
        self.group_id = ""
        self.bot_account = True

    def resolve_usergroup_id(self, _handle: str) -> str:
        return self.group_id

    def directory(self) -> list[RawAPIDict]:
        return [slack_member(slack_id, handle) for handle, slack_id in self.slack_ids.items()] + self.members

    def auth_test(self) -> RawAPIDict:
        return BOT_AUTH

    def get(self, method: str, _params: dict[str, str | int]) -> RawAPIDict:
        if not self.bot_account:
            raise SlackTokenMissingError(method)
        assert method == "users.list"
        return {"ok": True, "members": self.directory(), "response_metadata": {"next_cursor": ""}}

    def fetch_thread_replies(self, **_: object) -> list[RawAPIDict]:
        return self.replies

    def resolve_unique_active_user_id(self, handle: str) -> str:
        return resolve_unique_active_user_id(get=self.get, handle=handle)

    def post(self, *, text: str, **_: object) -> RawAPIDict:
        self.posted.append(text)
        self.replies.append({"text": text, "user": BOT_ID, "bot_id": BOT_BOT_ID})
        return {"ok": True}


class _ReRequestCase(TestCase):
    def setUp(self) -> None:
        review_nag_mention._group_id.cache_clear()
        self.enterContext(review_group_settings())
        ReviewRequestPost.objects.create(
            mr_url=_MR,
            slack_channel_id=REVIEW_CHANNEL_ID,
            slack_thread_ts="1.0",
            overlay="t3-teatree",
        )
        self.thread = _Thread()
        self.merge_request = FakeMergeRequest(_MR)
        self.owner_authored = True
        self.pause = PauseState.NOT_PAUSED
        egress = MagicMock(return_value=MagicMock(post=self.thread.post))
        for target, value in [
            ("GitLabMergeRequest.for_url", lambda _url: self.merge_request),
            ("is_self_authored", lambda *_: self.owner_authored),
            ("read_pause_state", lambda *_: self.pause),
            ("OnBehalfSlackEgress", egress),
        ]:
            self.enterContext(patch(f"teatree.colleague_review.review_rerequest.{target}", value))
        self.enterContext(
            patch("teatree.source_activity.actors.declared_identities_for_url", lambda _url: ("factory-bot",))
        )
        self.enterContext(owner_is("UOWNER001"))
        self.enterContext(our_merge_request_at(HEAD))
        clean_review_at(_MR, HEAD)
        ticks = itertools.count(step=1000.0)
        self.enterContext(patch("teatree.colleague_review.review_ping.time.monotonic", side_effect=lambda: next(ticks)))

    def _scan(self) -> list[str]:
        scanner = ReviewReRequestScanner(
            messaging=self.thread,
            hosts=(ForgeHostOf(lambda: self.merge_request),),
            identities=("the-owner",),
            overlay_name="t3-teatree",
        )
        return [signal.kind for signal in scanner.scan()]

    def _merge_main_after_the_addressing_push(self) -> None:
        later = "2026-10-05T11:00:00Z"
        versions = [
            {"head_commit_sha": _ADDRESSED, "created_at": PUSHED_AT},
            {"head_commit_sha": HEAD, "created_at": later},
        ]
        self.merge_request.versions = lambda: versions  # type: ignore[method-assign]
        self.merge_request.head_pushed_at = lambda _head: dt.datetime.fromisoformat(later)  # type: ignore[method-assign]


class TestAReviewIsReRequestedOncePerAddressedHead(_ReRequestCase):
    def test_posts_once_for_a_head_pushed_after_the_last_comment(self) -> None:
        assert self._scan() == ["factory_followup.rerequested"]
        assert self._scan() == []
        assert self.thread.posted == [
            f"<@UCOLLEAG1> could you please have another look? Comments addressed in {HEAD[:8]}."
        ]

    def test_the_configured_mention_precedes_the_engaged_reviewer_once_even_after_reacting(self) -> None:
        recipient = REVIEW_REQUEST_MENTION[2:-1]
        self.thread.slack_ids["request-recipient"] = recipient
        self.thread.replies[0]["reactions"] = [{"name": "eyes", "users": [recipient]}]

        with review_request_mention("t3-teatree"):
            assert self._scan() == ["factory_followup.rerequested"]
            assert self._scan() == []

        assert self.thread.posted == [f"{REVIEW_REQUEST_MENTION} {_REASKED}"]

    def test_the_configured_recipient_can_receive_a_rerequest_without_a_group(self) -> None:
        recipient = REVIEW_REQUEST_MENTION[2:-1]
        self.thread.slack_ids = {"request-recipient": recipient}
        self.thread.replies[0]["reactions"] = [{"name": "eyes", "users": [recipient]}]

        with review_group_settings(handle="", fallback=""), review_request_mention("t3-teatree"):
            assert self._scan() == ["factory_followup.rerequested"]
            assert self._scan() == []

        assert self.thread.posted == [
            f"{REVIEW_REQUEST_MENTION} could you please have another look? Comments addressed in {HEAD[:8]}."
        ]

    def test_an_owner_ask_to_the_configured_recipient_counts_when_another_reviewer_engaged(self) -> None:
        recipient = REVIEW_REQUEST_MENTION[2:-1]
        self.thread.slack_ids["request-recipient"] = recipient
        self.thread.replies[0]["reactions"] = [{"name": "eyes", "users": [recipient, "UCOLLEAG1"]}]
        self._merge_main_after_the_addressing_push()
        cases = ((HEAD, []), (_ADDRESSED, ["factory_followup.rerequest_already_asked"]))
        for requested_head, expected_signals in cases:
            with self.subTest(head=requested_head), review_request_mention("t3-teatree"):
                self.thread.posted.clear()
                self.thread.replies[1:] = [
                    {
                        "user": "UOWNER001",
                        "text": f"{REVIEW_REQUEST_MENTION} please review {requested_head[:8]}",
                        "ts": _slack_ts(AFTER_PUSH),
                    }
                ]

                assert (self._scan(), self.thread.posted) == (expected_signals, [])

    def test_a_head_without_the_factorys_clean_review_is_not_re_asked_and_its_review_is_armed(self) -> None:
        ReviewVerdict.objects.all().delete()
        armed: list[str] = []

        def arm(_dispatcher: AutoReviewTaskDispatcher, **where: object) -> bool:
            armed.append(str(where["head_sha"]))
            return True

        with patch.object(AutoReviewTaskDispatcher, "enqueue", autospec=True, side_effect=arm):
            kinds = self._scan()

        assert (kinds, self.thread.posted, armed) == ([], [], [HEAD])

    def test_a_head_the_gate_judged_other_than_the_one_addressed_posts_nothing(self) -> None:
        judged = "f" * 40
        clean_review_at(_MR, judged)

        with patch("teatree.loop.scanners.review_ask_gate.live_head", return_value=judged):
            kinds = self._scan()

        assert (kinds, self.thread.posted) == ([], [])

    def test_a_push_between_the_gate_and_the_reply_posts_nothing(self) -> None:
        with patch("teatree.loop.scanners.review_ask_gate.bound_head", return_value="f" * 40):
            kinds = self._scan()

        assert (kinds, self.thread.posted) == (["factory_followup.rerequest_gated"], [])

    def test_a_reply_that_pinged_nobody_is_said_again_with_the_reviewer(self) -> None:
        self.thread.replies.append(
            {"text": f"Comments addressed in {HEAD[:8]}, ready for another look.", "user": BOT_ID, "bot_id": BOT_BOT_ID}
        )

        assert self._scan() == ["factory_followup.rerequested"]
        assert self._scan() == []
        assert self.thread.posted == [
            f"<@UCOLLEAG1> could you please have another look? Comments addressed in {HEAD[:8]}."
        ]

    def test_our_own_re_ask_naming_this_merge_request_counts_as_asked(self) -> None:
        self._merge_main_after_the_addressing_push()
        for mention in ("<@UCOLLEAG1>", "<@UCOLLEAG1|a-colleague>", _GROUP.replace(">", f"|@{REVIEW_GROUP_HANDLE}>")):
            with self.subTest(mention=mention):
                self.thread.replies[1:] = [
                    {"user": "UOWNER001", "text": f"{mention} can you check {_ADDRESSED[:8]} again?", "ts": "2.0"}
                ]

                assert self._scan() == ["factory_followup.rerequest_already_asked"]

        assert self.thread.posted == []

    def test_an_incidental_or_sibling_mention_does_not_count_as_asked(self) -> None:
        self._merge_main_after_the_addressing_push()
        replies = {
            "the reviewer, about something else": {"user": "UOWNER001", "text": "<@UCOLLEAG1> staging is down"},
            "the review group, about something else": {"user": "UOWNER001", "text": f"{_GROUP} standup"},
            "a sibling request's re-ask": {
                "user": "UOWNER001",
                "text": "<@UCOLLEAG1> could you please have another look? Comments addressed in deadbeef.",
            },
            "a colleague naming this request": {"user": "UPEER0001", "text": f"<@UCOLLEAG1> {_ADDRESSED[:8]} ok?"},
            "the reviewer, naming this request without asking for a review": {
                "user": "UOWNER001",
                "text": f"<@UCOLLEAG1> {_ADDRESSED[:8]} CI is still failing",
            },
        }
        for case, reply in replies.items():
            with self.subTest(case=case):
                self.thread.replies[1:] = [{**reply, "ts": _slack_ts(AFTER_PUSH)}]
                self.thread.posted.clear()

                assert self._scan() == ["factory_followup.rerequested"]
                assert len(self.thread.posted) == 1

    def test_a_later_merge_push_does_not_reopen_a_re_ask_already_made(self) -> None:
        self._merge_main_after_the_addressing_push()
        self.thread.replies.append(
            {
                "user": "UOWNER001",
                "text": f"<@UCOLLEAG1> could you please have another look? Comments addressed in {_ADDRESSED[:8]}.",
                "ts": _slack_ts(AFTER_PUSH),
            }
        )

        assert self._scan() == ["factory_followup.rerequest_already_asked"]
        assert self.thread.posted == []

    def test_a_mention_from_before_the_push_does_not_count(self) -> None:
        stale_head = str(self.merge_request.versions()[0]["head_commit_sha"])
        self.thread.replies.append(
            {"user": "UOWNER001", "text": f"<@UCOLLEAG1> please review {stale_head[:8]}", "ts": _slack_ts(BEFORE_PUSH)}
        )

        assert self._scan() == ["factory_followup.rerequested"]

    def test_a_thread_a_colleague_or_another_app_started_gets_no_reply(self) -> None:
        roots = {"a colleague": {"user": "UCOLLEAG1"}, "another app": {"user": "UAPPUSER1", "bot_id": "B_OTHER"}}
        older = {
            "no earlier reply": [],
            "a mention-less earlier reply": [{"text": f"Comments addressed in {HEAD[:8]}, ready for another look."}],
        }
        for (root, author), (case, replies) in itertools.product(roots.items(), older.items()):
            with self.subTest(root=root, case=case):
                self.thread.replies[:] = [{"text": "Please review mine", **author}, *replies]
                with self.assertLogs("teatree.colleague_review.review_rerequest", "INFO") as logs:
                    assert self._scan() == []

                assert "a thread we did not start" in logs.output[0]
        assert self.thread.posted == []

    def test_a_thread_the_owner_or_the_bot_started_gets_the_reply(self) -> None:
        roots = {
            "the owner": {"user": "UOWNER001"},
            "the bot": {"user": BOT_ID, "bot_id": BOT_BOT_ID},
            "the bot, by bot_id alone": {"bot_id": BOT_BOT_ID},
        }
        for root, author in roots.items():
            with self.subTest(root=root):
                self.thread.replies[:] = [{"text": "Please review", **author}]
                self.thread.posted.clear()

                assert self._scan() == ["factory_followup.rerequested"]
                assert self.thread.posted == [_REASKED]

    def test_an_unknown_owner_posts_nothing_and_says_why(self) -> None:
        with (
            patch("teatree.colleague_review.review_ping.resolve_user_id", return_value=""),
            self.assertLogs("teatree.colleague_review.review_rerequest", "INFO") as logs,
        ):
            assert self._scan() == []

        assert "the owner's Slack id is unknown" in logs.output[0]
        assert self.thread.posted == []

    def test_a_colleague_naming_the_current_head_does_not_count_as_said(self) -> None:
        self.thread.replies.append(
            {"user": "UPEER0001", "text": f"<@UOWNER001> {HEAD[:8]} looks broken", "ts": _slack_ts(AFTER_PUSH)}
        )

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [_REASKED]

    def test_our_own_message_naming_the_head_without_asking_for_a_review_does_not_silence_it(self) -> None:
        for text in (f"<@UCOLLEAG1> {HEAD[:8]} CI is still failing", f"<@UCOLLEAG1> {HEAD[:8]} is green now"):
            with self.subTest(text=text):
                self.thread.replies[1:] = [{"user": "UOWNER001", "text": text, "ts": _slack_ts(AFTER_PUSH)}]
                self.thread.posted.clear()

                assert self._scan() == ["factory_followup.rerequested"]
                assert self.thread.posted == [_REASKED]

    def test_our_own_ask_that_names_the_head_but_not_the_reviewer_does_not_silence_it(self) -> None:
        stranger = f"<@USTRANGE1> could you please have another look? Comments addressed in {HEAD[:8]}."
        self.thread.replies.append({"user": "UOWNER001", "text": stranger, "ts": _slack_ts(AFTER_PUSH)})

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [_REASKED]

    def test_a_request_only_service_accounts_commented_on_asks_the_group_once(self) -> None:
        self.merge_request.threads = [_note_by("deploy-service")]
        self.thread.members = [slack_member("USERVICE1", "deploy-service", is_bot=True)]
        group_ask = f"{_GROUP} could you please have another look? Comments addressed in {HEAD[:8]}."

        assert self._scan() == ["factory_followup.rerequested"]
        assert self._scan() == []
        assert self.thread.posted == [group_ask]

    def test_an_unreadable_directory_pings_the_review_group_only(self) -> None:
        self.thread.replies[0]["reactions"] = [{"name": "eyes", "users": [BOT_ID, "UAPPUSER1"]}]
        self.thread.replies.append({"text": "on it", "user": "UGUEST001"})
        unreadable = patch.object(self.thread, "get", side_effect=RuntimeError("users.list down"))
        # auth.test fails first: a successful probe is memoised on the backend for the process.
        for case, auth in {"auth.test fails too": RuntimeError("refused"), "auth.test answers": BOT_AUTH}.items():
            with self.subTest(case=case), unreadable:
                self.thread.posted.clear()
                self.thread.replies[2:] = []
                answer = {"side_effect": auth} if isinstance(auth, Exception) else {"return_value": auth}
                with patch.object(self.thread, "auth_test", **answer):
                    assert self._scan() == ["factory_followup.rerequested"]

                assert self.thread.posted == [
                    f"{_GROUP} could you please have another look? Comments addressed in {HEAD[:8]}."
                ]

    def test_bots_apps_and_guests_are_never_pinged_even_when_auth_test_fails(self) -> None:
        self.thread.members = [
            slack_member(BOT_ID, "factory-bot", is_bot=True),
            slack_member("UAPPUSER1", "deploy-app", is_app_user=True),
            slack_member("UGUEST001", "a-guest", is_restricted=True),
        ]
        self.thread.replies[0]["reactions"] = [{"name": "eyes", "users": [BOT_ID, "UAPPUSER1"]}]
        self.thread.replies.append({"text": "on it", "user": "UGUEST001"})

        with patch.object(self.thread, "auth_test", side_effect=RuntimeError("auth.test refused")):
            assert self._scan() == ["factory_followup.rerequested"]

        assert self.thread.posted == [_REASKED]

    def test_a_reply_that_would_ping_nobody_is_refused_not_posted(self) -> None:
        self.thread.slack_ids = {}
        ReviewRequestPost.objects.update(overlay="another-overlay")
        scanner = ReviewReRequestScanner(
            messaging=self.thread,
            hosts=(ForgeHostOf(lambda: self.merge_request),),
            identities=("the-owner",),
            overlay_name="another-overlay",
        )

        assert [signal.kind for signal in scanner.scan()] == ["factory_followup.rerequest_failed"]
        assert self.thread.posted == []

    def test_a_thread_the_owner_answered_but_the_reviewer_left_open_is_re_asked(self) -> None:
        thread = colleague_note(resolved=False)
        thread["notes"].append({"author": {"username": "the-owner"}, "created_at": BEFORE_PUSH, "system": False})
        self.merge_request.threads = [thread]

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [
            f"<@UCOLLEAG1> could you please have another look? Comments addressed in {HEAD[:8]}."
        ]

    def test_a_thread_outside_the_crew_channel_still_re_asks_the_reviewer_who_engaged(self) -> None:
        ReviewRequestPost.objects.update(slack_channel_id=_OUTSIDE_CHANNEL)

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [_REASKED]

    def test_a_thread_outside_the_crew_channel_never_falls_back_to_the_review_group(self) -> None:
        ReviewRequestPost.objects.update(slack_channel_id=_OUTSIDE_CHANNEL)
        self.thread.slack_ids = {}

        assert self._scan() == ["factory_followup.rerequest_failed"]
        assert self.thread.posted == []

    def test_stays_silent_unless_every_condition_holds(self) -> None:
        cases = {
            "approved": {"approvers": [approval("a-colleague", AFTER_PUSH)]},
            "draft": {"draft": True},
            "red CI": {"pipeline": "failed"},
            "unresolved thread": {"threads": [colleague_note(resolved=False)]},
            "comment after the push": {"threads": [colleague_note(AFTER_PUSH)]},
            "no reviewer comment": {"threads": []},
            "merged": {"state": "merged"},
        }
        for case, fields in cases.items():
            with self.subTest(case=case):
                self.merge_request = FakeMergeRequest(_MR, **fields)

                assert self._scan() == []

        assert self.thread.posted == []

    def test_stays_silent_on_a_paused_or_colleague_request(self) -> None:
        self.pause = PauseState.PAUSED
        assert self._scan() == []
        self.pause = PauseState.NOT_PAUSED
        self.owner_authored = False
        assert self._scan() == []
        assert self.thread.posted == []

    def test_a_held_merge_request_is_not_re_asked(self) -> None:
        refuse_start_forever(Ticket.objects.create(issue_url=_MR, overlay="t3-teatree"), by="owner")

        assert self._scan() == []
        assert self.thread.posted == []

    @pytest.mark.real_review_routes
    def test_an_open_request_on_a_factory_built_repo_gets_no_reply_and_stays_open(self) -> None:
        ReviewRequestPost.objects.update(mr_url=_BILLINGAPI_MR)
        self.merge_request = FakeMergeRequest(_BILLINGAPI_MR)

        assert self._scan() == []
        assert self.thread.posted == []
        assert ReviewRequestPost.objects.get().done_at is None


class TestAReAskNamesTheColleaguesWhoEngaged(_ReRequestCase):
    def test_a_reviewer_the_directory_cannot_map_leaves_the_ask_to_the_review_group(self) -> None:
        self.thread.slack_ids = {}

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [f"{_GROUP} could you please have another look? Comments addressed in {HEAD[:8]}."]

    def test_a_reviewer_with_a_general_comment_and_an_approval_a_push_reset_is_asked_by_name(self) -> None:
        reviewer = {"username": "a-colleague"}
        general = {"author": reviewer, "created_at": BEFORE_PUSH, "system": False, "resolvable": False}
        approved = {
            "author": reviewer,
            "created_at": BEFORE_PUSH,
            "system": True,
            "body": "approved this merge request",
        }
        self.merge_request.threads = [{"notes": [general]}, {"notes": [approved]}]

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [_REASKED]

    def test_the_review_group_is_the_one_the_handle_resolves_to(self) -> None:
        self.thread.group_id = "S0RESOLVED"
        self.thread.slack_ids = {}

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [
            f"<!subteam^S0RESOLVED> could you please have another look? Comments addressed in {HEAD[:8]}."
        ]

    def test_a_colleague_who_only_reacted_or_replied_in_the_thread_is_asked_too(self) -> None:
        self.thread.slack_ids |= {"a-reactor": "UREACTOR1", "a-poster": "UPOSTER01"}
        self.thread.replies[0]["reactions"] = [{"name": "eyes", "users": ["UOWNER001", "UREACTOR1"]}]
        self.thread.replies.append({"text": "nice one", "user": "UPOSTER01"})

        assert self._scan() == ["factory_followup.rerequested"]
        names = "<@UCOLLEAG1> <@UPOSTER01> <@UREACTOR1>"
        assert self.thread.posted == [f"{names} could you please have another look? Comments addressed in {HEAD[:8]}."]

    def test_an_unmapped_reviewer_beside_a_mapped_one_does_not_bring_in_the_group(self) -> None:
        self.merge_request.threads = [colleague_note(), _note_by("c-unknown")]

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [_REASKED]
        assert "subteam" not in self.thread.posted[0]

    def test_every_reviewer_is_named_however_many_commented(self) -> None:
        logins = [f"reviewer-{index}" for index in range(7)]
        self.thread.slack_ids = {login: f"UREVIEW{index}" for index, login in enumerate(logins)}
        self.merge_request.threads = [_note_by(login) for login in logins]
        named = " ".join(f"<@UREVIEW{index}>" for index in range(7))

        assert self._scan() == ["factory_followup.rerequested"]
        assert self.thread.posted == [f"{named} could you please have another look? Comments addressed in {HEAD[:8]}."]


def _slack_ts(iso: str) -> str:
    return f"{dt.datetime.fromisoformat(iso).timestamp():.6f}"


def _note_by(username: str) -> RawAPIDict:
    note = {"author": {"username": username}, "created_at": BEFORE_PUSH, "system": False}
    return {"notes": [{**note, "resolvable": True, "resolved": True}]}
