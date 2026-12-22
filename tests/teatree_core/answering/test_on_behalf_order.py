"""An admin's own Slack order to post or approve in their name is the authorization for exactly what it refers to."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from teatree.cli.review.authorize import resolve_live_authorization
from teatree.core.answering.on_behalf_order import consenting_people
from teatree.core.models import AutoReviewDispatch, OnBehalfApproval, OperatorIdentity, PendingChatInjection, Ticket
from teatree.core.models.on_behalf_approval import ORDER_LIFETIME
from teatree.core.publishing.forge_head import ForgeHead
from teatree.loop.owner_grant_recorder import OwnerMessage, record_owner_message
from tests._owner_channel import OWNER_SLACK_ID
from tests.teatree_core._on_behalf_gate_helpers import seed_away_posture

_DM = "D-ADMIN"
_ROOT = "100.000100"
_REVIEW_CHANNEL = "C-REVIEWS"
_PERMALINK = f"https://acme.slack.com/archives/{_REVIEW_CHANNEL}/p200000300"
_PRODUCT = "https://gitlab.example.test/acme/product/-/merge_requests/20"
_CLIENT = "https://gitlab.example.test/acme/client/-/merge_requests/13"
_TRANSLATIONS = "https://gitlab.example.test/acme/translations/-/merge_requests/32"
_TARGETS = {"acme/product!20", "acme/client!13", "acme/translations!32"}
_APPROVAL_TARGETS = {f"gitlab@gitlab.example.test:{target}" for target in _TARGETS}


def _authorized_targets() -> set[tuple[str, str, str]]:
    return {(target, "approve", "gitlab:the.admin") for target in _APPROVAL_TARGETS} | {
        (target, action, "gitlab:the.admin")
        for target in _TARGETS
        for action in ("post_comment", "reply_to_discussion")
    }


_CUT_LABEL = _TRANSLATIONS.rsplit("/", 1)[0] + "/…"
_REVIEW_REQUEST = f"Please review <{_PRODUCT}|!20>, <{_CLIENT}|client !13> and <{_TRANSLATIONS}|{_CUT_LABEL}>"
_ORDER = "post findings and/or approve on my behalf"


class _AdminThread(TestCase):
    def setUp(self) -> None:
        admin = get_user_model().objects.create_user("admin", is_superuser=True, is_staff=True)
        OperatorIdentity.objects.create(user=admin, platform="slack", handle=OWNER_SLACK_ID)
        OperatorIdentity.objects.create(user=admin, platform="gitlab", handle="the.admin")
        self.slack = MagicMock()
        self.slack.user_id = OWNER_SLACK_ID
        self.linked_author = OWNER_SLACK_ID
        self.linked_edit: dict[str, object] = {}
        self.slack.fetch_message.side_effect = lambda *, channel, ts: (
            {"text": _REVIEW_REQUEST, "user": self.linked_author, "ts": ts, **self.linked_edit}
            if (channel, ts) == (_REVIEW_CHANNEL, "200.000300")
            else {}
        )
        self.slack.open_dm.return_value = _DM
        self.slack.post_message.return_value = {"ok": True, "ts": "900.000100"}
        self.slack.get_permalink.return_value = "https://acme.slack.com/archives/D-ADMIN/p900000100"
        self.said = 0
        head = ForgeHead(head_sha="a" * 40, approved_at_head=False)
        self.enterContext(patch("teatree.core.answering.on_behalf_order.read_forge_head", return_value=head))

    def say(self, text: str, *, user: str = OWNER_SLACK_ID, thread_ts: str = _ROOT, ts: str = "") -> None:
        self.said += 1
        ts = ts or f"300.{self.said:06d}"
        PendingChatInjection.objects.get_or_create(
            channel=_DM, slack_ts=ts, defaults={"text": text, "user_id": user, "thread_ts": thread_ts}
        )
        message = OwnerMessage(user=user, channel=_DM, ts=ts, thread_ts=thread_ts, text=text)
        record_owner_message(overlay="acme", backend=self.slack, message=message)

    def start_thread(self, *, user: str = OWNER_SLACK_ID) -> None:
        PendingChatInjection.objects.create(
            channel=_DM, slack_ts=_ROOT, text=f"<{_PERMALINK}|{_PERMALINK}>", user_id=user, thread_ts=""
        )

    @staticmethod
    def authorized() -> set[tuple[str, str, str]]:
        rows = OnBehalfApproval.objects.filter(consumed_at__isnull=True)
        return set(rows.values_list("target", "action", "approver_id"))


class TestHisOrderAuthorizesWhatHisThreadLinks(_AdminThread):
    def test_an_order_under_his_link_to_his_own_message_authorizes_its_three_merge_requests_as_him(self) -> None:
        self.start_thread()

        self.say(_ORDER)

        assert self.authorized() == _authorized_targets()
        assert set(OnBehalfApproval.objects.values_list("source", flat=True)) == {f"slack:{_DM}:300.000001"}

    def test_his_order_starts_the_review_of_every_merge_request_it_refers_to(self) -> None:
        self.start_thread()

        self.say(_ORDER)

        armed = set(AutoReviewDispatch.objects.exclude(task=None).values_list("pr_url", flat=True))
        reviews = Ticket.objects.filter(role=Ticket.Role.REVIEWER).values_list("issue_url", flat=True)
        assert armed == set(reviews) == {_PRODUCT, _CLIENT, _TRANSLATIONS}

    def test_one_order_covers_every_post_and_reply_on_its_merge_requests_in_the_away_posture(self) -> None:
        seed_away_posture()
        self.start_thread()
        self.say(_ORDER)

        for action in ("post_comment", "post_comment", "reply_to_discussion", "reply_to_discussion"):
            assert OnBehalfApproval.consume("acme/product!20", action) is not None
        decision = resolve_live_authorization(scope="acme/product!20", action="post_comment")

        assert (decision.refusal, decision.token_required) == ("", False)

    def test_the_approval_it_records_is_spent_by_one_approval(self) -> None:
        self.start_thread()
        self.say(_ORDER)

        assert OnBehalfApproval.consume(_PRODUCT, "approve") is not None
        assert OnBehalfApproval.consume(_PRODUCT, "approve") is None

    def test_a_link_in_his_own_order_authorizes_that_merge_request_alone(self) -> None:
        self.say(f"approve {_CLIENT} on my behalf", thread_ts="")

        assert self.authorized() == {("gitlab@gitlab.example.test:acme/client!13", "approve", "gitlab:the.admin")}

    def test_the_same_message_delivered_twice_records_one_set(self) -> None:
        self.start_thread()

        self.say(_ORDER, ts="300.000777")
        self.say(_ORDER, ts="300.000777")

        assert OnBehalfApproval.objects.count() == len(_TARGETS) * 3


class TestNothingElseAuthorizesAnything(_AdminThread):
    def test_the_same_words_from_someone_who_is_no_admin_record_nothing(self) -> None:
        self.start_thread(user="U-COLLEAGUE")

        self.say(_ORDER, user="U-COLLEAGUE")

        assert OnBehalfApproval.objects.count() == 0

    def test_a_quoted_or_forwarded_order_records_nothing(self) -> None:
        self.start_thread()

        self.say(f"> {_ORDER}\nwhat do you think of this?")

        assert OnBehalfApproval.objects.count() == 0

    def test_his_request_for_a_full_review_under_a_colleagues_review_request_is_the_order(self) -> None:
        self.linked_author = "U-COLLEAGUE"
        self.start_thread()

        self.say("Skimming is not enough. Please do a thorough review")

        assert self.authorized() == _authorized_targets()
        assert AutoReviewDispatch.objects.exclude(task=None).count() == len(_TARGETS)
        [listed] = self.slack.post_message.call_args_list
        assert all(url in str(listed) for url in (_PRODUCT, _CLIENT, _TRANSLATIONS))

    def test_a_linked_message_a_bot_posted_or_with_a_disguised_link_is_only_shown_back(self) -> None:
        self.linked_author = "U-COLLEAGUE"
        self.start_thread()
        extra_link = {"blocks": [{"elements": [{"url": "https://gitlab.example.test/acme/x/-/merge_requests/1"}]}]}
        for shape in ({"bot_id": "B1"}, {"subtype": "bot_message"}, {"app_id": "A1"}, {"files": [{}]}, extra_link):
            with self.subTest(shape=shape):
                self.linked_edit = shape
                self.say("Skimming is not enough. Please do a thorough review")

                assert OnBehalfApproval.objects.count() == 0

    def test_a_label_naming_another_merge_request_makes_the_message_shown_back_for_his_confirmation(self) -> None:
        self.linked_author = "U-COLLEAGUE"
        self.start_thread()
        prefix_of_another = _PRODUCT.rsplit("/", 1)[0] + "/90"
        for label in (
            "!115",
            "other !20",
            "duct !20",
            "see the fix",
            _PRODUCT[:30] + "…",
            prefix_of_another,
            prefix_of_another + "…",
        ):
            with self.subTest(label=label):
                message = {"text": f"Please review <{_PRODUCT}|{label}>", "user": "U-COLLEAGUE"}
                self.slack.fetch_message.side_effect = lambda *, channel, ts, m=message: {**m, "ts": ts}

                self.say("Skimming is not enough. Please do a thorough review")

                assert OnBehalfApproval.objects.count() == 0
        assert _PRODUCT in str(self.slack.post_message.call_args_list[-1])

    def _linked(self, message: dict[str, object]) -> None:
        self.linked_author = "U-COLLEAGUE"
        self.start_thread()
        self.slack.fetch_message.side_effect = lambda *, channel, ts: {"user": "U-COLLEAGUE", **message, "ts": ts}

    def test_a_typed_review_request_with_its_rich_text_blocks_is_taken_as_written(self) -> None:
        links = [{"type": "link", "url": url, "text": "!n"} for url in (_PRODUCT, _CLIENT)]
        blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": links}]}]
        self._linked({"text": f"Please review <{_PRODUCT}|!20> and <{_CLIENT}|!13>", "blocks": blocks})

        self.say("Skimming is not enough. Please do a thorough review")

        assert {target for target, _act, _who in self.authorized()} == {
            "acme/product!20",
            "acme/client!13",
            "gitlab@gitlab.example.test:acme/product!20",
            "gitlab@gitlab.example.test:acme/client!13",
        }

    def test_rich_content_that_links_other_merge_requests_than_the_text_is_shown_back(self) -> None:
        blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": []}]}]
        self._linked({"text": f"Please review <{_PRODUCT}|!20>", "blocks": blocks})

        self.say("Skimming is not enough. Please do a thorough review")

        assert OnBehalfApproval.objects.count() == 0

    def test_a_label_naming_another_request_with_any_scheme_case_is_shown_back(self) -> None:
        self._linked({"text": f"Please review <{_PRODUCT.replace('https', 'HTTPS')}|!115>"})

        self.say("Skimming is not enough. Please do a thorough review")

        assert OnBehalfApproval.objects.count() == 0

    def test_a_link_whose_shown_address_is_another_one_makes_the_message_shown_back(self) -> None:
        self.linked_author = "U-COLLEAGUE"
        self.start_thread()
        disguised = f"Please review <{_PRODUCT}|{_CLIENT}>"
        message = {"text": disguised, "user": "U-COLLEAGUE"}
        self.slack.fetch_message.side_effect = lambda *, channel, ts: {**message, "ts": ts, "channel": channel}

        self.say("Skimming is not enough. Please do a thorough review")

        assert OnBehalfApproval.objects.count() == 0

    def test_a_linked_message_someone_else_edited_is_shown_back_and_his_reply_with_the_links_is_the_order(self) -> None:
        self.linked_author = "U-COLLEAGUE"
        self.linked_edit = {"edited": {"user": "U-COLLEAGUE", "ts": "200.000400"}}
        self.start_thread()

        self.say(_ORDER)
        shown = str(self.slack.post_message.call_args_list)
        self.say(f"approve {_PRODUCT} and {_CLIENT} on my behalf")

        assert all(url in shown for url in (_PRODUCT, _CLIENT, _TRANSLATIONS))
        assert self.authorized() == {
            ("gitlab@gitlab.example.test:acme/product!20", "approve", "gitlab:the.admin"),
            ("gitlab@gitlab.example.test:acme/client!13", "approve", "gitlab:the.admin"),
        }

    def test_a_link_someone_else_posted_in_his_thread_is_not_his_reference(self) -> None:
        self.start_thread(user="U-COLLEAGUE")

        self.say(_ORDER)

        assert OnBehalfApproval.objects.count() == 0

    def test_an_order_that_refers_to_no_merge_request_says_why_in_his_thread(self) -> None:
        self.say(_ORDER)

        assert OnBehalfApproval.objects.count() == 0
        [call] = self.slack.post_message.call_args_list
        assert "link no merge request" in str(call)

    def test_a_question_or_a_refusal_is_no_order(self) -> None:
        self.start_thread()

        self.say("can you approve on my behalf when I ask?")
        self.say("never post on my behalf")

        assert OnBehalfApproval.objects.count() == 0


class TestOneAdminIsOneConsentWhateverItsSpelling(_AdminThread):
    def test_a_bare_handle_a_slack_id_and_the_gitlab_key_of_one_admin_are_one_consent(self) -> None:
        for spelled in ("the.admin", OWNER_SLACK_ID, "gitlab:the.admin", f"slack:{OWNER_SLACK_ID}"):
            OnBehalfApproval.record("acme/product!31", "approve", spelled)

        assert consenting_people("acme/product!31", "approve") == ["gitlab:the.admin"]

    def test_two_admins_stay_two_consents(self) -> None:
        OnBehalfApproval.record("acme/product!31", "approve", "gitlab:the.admin")
        OnBehalfApproval.record("acme/product!31", "approve", "gitlab:someone.else")

        assert consenting_people("acme/product!31", "approve") == ["gitlab:someone.else", "gitlab:the.admin"]


class TestAStandingOrderIsBounded(_AdminThread):
    def test_an_order_stands_for_a_day_and_then_authorizes_nothing(self) -> None:
        self.start_thread()
        self.say(_ORDER)
        OnBehalfApproval.objects.update(created_at=timezone.now() - ORDER_LIFETIME - timedelta(minutes=1))

        assert OnBehalfApproval.consume("acme/product!20", "post_comment") is None
        assert "not authorized" in resolve_live_authorization(scope="acme/product!20", action="post_comment").refusal

    def test_his_message_withdrawing_it_ends_every_standing_order_of_his(self) -> None:
        self.start_thread()
        self.say(_ORDER)

        self.say("stop posting and approving on my behalf")

        assert OnBehalfApproval.objects.live().count() == 0

    def test_a_typed_consent_acts_only_as_the_owner_it_is_read_for(self) -> None:
        OnBehalfApproval.record("acme/product!31", "approve", "gitlab:someone.else")
        OnBehalfApproval.record("acme/product!31", "approve", "gitlab:the.owner")

        assert consenting_people("acme/product!31", "approve", typed_as="gitlab:the.owner") == ["gitlab:the.owner"]
        assert consenting_people("acme/product!31", "approve", typed_as="") == []
