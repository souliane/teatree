import datetime as dt
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.colleague_review import review_nag_mention
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import ReviewRequestPost
from teatree.core.overlay_loader import get_overlay
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from tests._fake_slack_directory import BOT_AUTH, owner_is
from tests._review_group import FALLBACK_GROUP_ID, REVIEW_CHANNEL_ID, REVIEW_GROUP_HANDLE, review_group_settings

_CHANNEL = REVIEW_CHANNEL_ID
_NOW = dt.datetime(2026, 10, 5, 12, tzinfo=dt.UTC)
# A sibling group the nag must never name.
_ENGINEERS_GROUP = "S0ENGINEERS"


class _Slack:
    def __init__(self, usergroup_id: str = "", error: Exception | None = None) -> None:
        self.usergroup_id = usergroup_id
        self.error = error
        self.lookups: list[str] = []

    def resolve_usergroup_id(self, handle: str) -> str:
        self.lookups.append(handle)
        if self.error is not None:
            raise self.error
        if handle == "engineers":
            return _ENGINEERS_GROUP
        return self.usergroup_id if handle == REVIEW_GROUP_HANDLE else ""

    def auth_test(self) -> RawAPIDict:
        return BOT_AUTH

    def fetch_thread_replies(self, **_: object) -> list[RawAPIDict]:
        return []

    @staticmethod
    def resolve_user_id(_handle: str) -> str:
        return ""


class TestTheReviewNagMentionsTheReviewGroup(TestCase):
    def setUp(self) -> None:
        review_nag_mention._group_id.cache_clear()
        self.enterContext(review_group_settings())
        self.enterContext(patch("teatree.source_activity.actors.declared_identities_for_url", return_value=()))
        self.enterContext(owner_is("U_OWNER"))
        self.enterContext(patch.object(review_nag_mention.time, "monotonic", return_value=1000.0))
        guard = "teatree.core.gates.review_request_guard"
        target = GuardTarget(channel_id=_CHANNEL, channel_name="review", token="")
        self.enterContext(patch(f"{guard}.resolve_guard_target", return_value=target))
        absent = ReconcileResult(ReconcileStatus.ABSENT)
        self.enterContext(patch(f"{guard}.reconcile_out_of_band", return_value=absent))
        self.egress: MagicMock = self.enterContext(patch("teatree.loop.scanners.review_nag.OnBehalfSlackEgress"))
        self.egress.return_value.post.return_value = {"ok": True, "ts": "reply.1"}

    def _nag_text(self, overlay: str, slack: _Slack) -> str:
        sequence = ReviewRequestPost.objects.count() + 12
        post = ReviewRequestPost.objects.create(
            mr_url=f"https://gitlab.com/example-group/example-product/-/merge_requests/{sequence}",
            overlay=overlay,
            slack_channel_id=_CHANNEL,
            slack_thread_ts=f"{sequence}.0",
        )
        posted_before = self.egress.return_value.post.call_count
        ReviewNagScanner(messaging=slack, overlay_name=overlay)._post_reask(post, slack, _NOW, dt.timedelta(days=1))
        assert self.egress.return_value.post.call_count == posted_before + 1
        return self.egress.return_value.post.call_args.kwargs["text"]

    def test_a_factory_row_pings_the_factory_review_user_group(self) -> None:
        text = self._nag_text(FACTORY_OVERLAY, _Slack("S0RESOLVED"))

        assert text.startswith("<!subteam^S0RESOLVED>")
        assert _ENGINEERS_GROUP not in text

    def test_an_unresolved_handle_warns_once_and_uses_the_configured_fallback(self) -> None:
        for error in (None, RuntimeError("directory unavailable")):
            with self.subTest(error=error):
                review_nag_mention._group_id.cache_clear()
                slack = _Slack(error=error)
                with self.assertLogs(review_nag_mention.logger, level="WARNING") as logs:
                    texts = [self._nag_text(FACTORY_OVERLAY, slack) for _ in range(2)]

                assert all(text.startswith(f"<!subteam^{FALLBACK_GROUP_ID}>") for text in texts)
                assert all(_ENGINEERS_GROUP not in text for text in texts)
                assert len(logs.output) == 1
                assert REVIEW_GROUP_HANDLE in logs.output[0]
                assert "fallback" in logs.output[0]
                assert slack.lookups == [REVIEW_GROUP_HANDLE]

    def test_the_group_looked_up_is_the_one_the_instance_sets(self) -> None:
        slack = _Slack()
        with patch.object(get_overlay(FACTORY_OVERLAY).config, "review_nag_group_handle", "engineers"):
            text = self._nag_text(FACTORY_OVERLAY, slack)

        assert slack.lookups == ["engineers"]
        assert text.startswith(f"<!subteam^{_ENGINEERS_GROUP}>")

    def test_one_group_lookup_serves_every_ping_until_the_next_tick(self) -> None:
        slack = _Slack("S0RESOLVED")
        for tick in (1000.0, 1120.0):
            with patch.object(review_nag_mention.time, "monotonic", return_value=tick):
                texts = [self._nag_text(FACTORY_OVERLAY, slack) for _ in range(3)]

            assert all(text.startswith("<!subteam^S0RESOLVED>") for text in texts)
        assert slack.lookups == [REVIEW_GROUP_HANDLE, REVIEW_GROUP_HANDLE]
