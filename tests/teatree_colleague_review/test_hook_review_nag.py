import datetime as dt
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.colleague_review.review_ping import MentionlessPingError
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import ReviewRequestPost
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY

_NOW = dt.datetime(2026, 10, 6, 12, tzinfo=dt.UTC)
_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_CORE_MENTION = "<!subteam^S0CORE>"


class TestTheReviewNagAsksTheOverlayForItsText(TestCase):
    def setUp(self) -> None:
        guard = "teatree.core.gates.review_request_guard"
        target = GuardTarget(channel_id="C1", channel_name="review", token="")
        self.enterContext(patch(f"{guard}.resolve_guard_target", return_value=target))
        self.enterContext(patch(f"{guard}.reconcile_out_of_band", return_value=ReconcileResult(ReconcileStatus.ABSENT)))
        self.egress = self.enterContext(patch("teatree.loop.scanners.review_nag.OnBehalfSlackEgress"))
        self.egress.return_value.post.return_value = {"ok": True, "ts": "reply.1"}
        self.enterContext(patch("teatree.loop.scanners.review_nag.reask_group_mention", return_value=_CORE_MENTION))
        self.post = ReviewRequestPost.objects.create(
            mr_url=_MR, overlay=FACTORY_OVERLAY, slack_channel_id="C1", slack_thread_ts="1790000000.000100"
        )
        self.review = get_overlay(FACTORY_OVERLAY)

    def nag(self, overlay_name: str = FACTORY_OVERLAY):
        messaging = MagicMock()
        messaging.fetch_thread_replies.return_value = []
        scanner = ReviewNagScanner(messaging=messaging, overlay_name=overlay_name, identities=("the-owner",))
        return scanner._post_reask(self.post, messaging, _NOW, dt.timedelta(days=1))

    def posted_text(self) -> str:
        return self.egress.return_value.post.call_args.kwargs["text"]

    def test_the_text_the_overlay_returns_is_posted_instead_of_the_configured_mention(self) -> None:
        with patch.object(self.review, "review_nag_text", return_value=("<!subteam^S0ENGINEERS> look again", "")):
            self.nag()

        assert self.posted_text() == "<!subteam^S0ENGINEERS> look again"

    def test_a_refusal_the_overlay_returns_stops_the_nag_before_the_claim(self) -> None:
        with patch.object(self.review, "review_nag_text", return_value=("", "nobody to mention")):
            signal = self.nag()

        assert signal is not None
        assert (signal.kind, signal.summary) == ("review_nag.mentionless", "nobody to mention")
        self.egress.return_value.post.assert_not_called()
        self.post.refresh_from_db()
        assert self.post.nag_count == 0

    def test_a_ping_the_overlay_library_refuses_crosses_the_hook_as_a_return_value(self) -> None:
        refusal = MentionlessPingError("could you please have another look?")
        with patch("teatree.colleague_review.review_ping.review_nag_text", side_effect=refusal):
            assert self.review.review_nag_text(self.post, MagicMock(), ()) == ("", str(refusal))

    def test_core_keeps_its_configured_mention_when_the_overlay_words_nothing(self) -> None:
        with patch.object(self.review, "review_nag_text", None):
            self.nag()

        assert self.posted_text() == f"{_CORE_MENTION} could you please have another look?"

    def test_core_keeps_its_configured_mention_for_a_scanner_no_overlay_is_registered_under(self) -> None:
        self.nag("an-overlay-nobody-registered")

        assert self.posted_text() == f"{_CORE_MENTION} could you please have another look?"
