"""A bot that speaks only in its owner's DM reads a review channel as the owner and writes nothing there."""

from unittest.mock import patch

from django.test import TestCase

from teatree.loop.scanners.slack_broadcasts import BackendChannelHistoryFetcher, MrState, SlackBroadcastsScanner
from tests.teatree_backends.slack.test_owner_dm_only_outbound import PERSON, _backend

CHANNEL = "C0REVIEWS01"
MRS = {
    "1.0": "https://gitlab.com/acme-group/widgets/-/merge_requests/1",
    "2.0": "https://gitlab.com/acme-group/widgets/-/merge_requests/2",
}


def _classify(urls: list[str]) -> list[MrState]:
    return [MrState(url=url, merged=False, approved=url == MRS["2.0"], author_username="colleague") for url in urls]


def _slack(method: str, **_kwargs: object) -> dict[str, object]:
    history = [{"ts": ts, "text": f"please review {url}"} for ts, url in MRS.items()]
    return {"ok": True, "messages": history} if method == "conversations.history" else {"ok": True}


class TestADmOnlyBotsReviewChannel(TestCase):
    def test_it_is_read_with_the_owner_s_token_and_nothing_is_written_there(self) -> None:
        bot = _backend()

        with (
            patch.object(bot._http, "get", side_effect=_slack) as get,
            patch.object(bot._http, "post", return_value={"ok": True}) as post,
        ):
            signals = SlackBroadcastsScanner(
                backend=bot,
                channels=[CHANNEL],
                fetch_channel_history=BackendChannelHistoryFetcher(backend=bot),
                classify_mrs=_classify,
            ).scan()

        assert {signal.payload["url"] for signal in signals} == set(MRS.values())
        history_reads = [call for call in get.call_args_list if call.args[0] == "conversations.history"]
        assert [call.kwargs["token"] for call in history_reads] == [PERSON]
        assert [call.args[0] for call in post.call_args_list if call.args[0] != "auth.test"] == []
