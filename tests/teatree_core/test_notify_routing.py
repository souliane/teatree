"""Every message for a person is written to the dashboard first; a chat, when one is set up, only mirrors it."""

from unittest.mock import MagicMock

from django.test import TestCase
from django.urls import reverse

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing, DeferredQuestion, KnownIssue
from teatree.core.notify import notify_user_outcome
from teatree.core.notify_types import NotifyKind, NotifyOptions, NotifyOutcome
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from tests._owner_channel import owner_card
from tests.teatree_dash.signed_in import signed_in

_NOTICE = "The scorecard of the import fix is ready."


def _notify(key: str, *, options: NotifyOptions | None = None) -> NotifyOutcome:
    return notify_user_outcome(
        _NOTICE,
        kind=NotifyKind.INFO,
        idempotency_key=key,
        audience=NotifyAudience.ADMIN_DELIVERY,
        options=options or NotifyOptions(),
    )


class TestEveryMessageForAPersonIsOnTheDashboard(TestCase):
    def setUp(self) -> None:
        self.admin = signed_in("amy", DashRole.ADMIN)

    def _admin_page(self) -> str:
        return self.admin.get(reverse("dash:conversations")).text

    def _message_log(self) -> str:
        """The open conversation's messages; the list and the heading repeat its opening words."""
        return self._admin_page().partition('role="log"')[2].partition("</ol>")[0]

    def test_with_no_chat_set_up_a_notice_is_delivered_on_the_dashboard_and_nothing_reports_a_missing_chat(
        self,
    ) -> None:
        outcome = _notify("scorecard:ticket:1")

        assert (outcome.sent, outcome.channel) == (True, "dashboard")
        assert BotPing.objects.get(idempotency_key="scorecard:ticket:1").status == BotPing.Status.SENT
        assert not KnownIssue.objects.open().exists()
        assert self._message_log().count(_NOTICE) == 1

    def test_a_chat_only_mirrors_a_notice_the_dashboard_already_shows(self) -> None:
        shown_before_the_chat_post: list[bool] = []

        def post(**_kwargs: object) -> dict[str, object]:
            shown_before_the_chat_post.append(_NOTICE in self._admin_page())
            return {"ok": True, "ts": "1800000000.000100"}

        chat = MagicMock()
        chat.open_dm.return_value = "D0OWNER"
        chat.get_permalink.return_value = "https://chat.example/archives/D0OWNER/p1800000000000100"
        chat.post_message.side_effect = post
        chat.post_routed.side_effect = post

        outcome = _notify("scorecard:ticket:2", options=NotifyOptions(backend=chat, user_id="U0OWNER"))

        assert (outcome.sent, shown_before_the_chat_post) == (True, [True])
        assert self._message_log().count(_NOTICE) == 1

    def test_with_no_chat_set_up_a_card_waits_in_the_inbox_and_nothing_reports_a_missing_chat(self) -> None:
        DeferredQuestion.record("Can I publish the prepared change?", card=owner_card(), composed=True)

        DeferredQuestionPosterScanner().scan()
        DeferredQuestionPosterScanner().scan()

        assert DeferredQuestion.owner_pending().count() == 1
        assert not BotPing.objects.exists()
        assert not KnownIssue.objects.open().exists()
