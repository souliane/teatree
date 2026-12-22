"""Tests for the SlackMentionsScanner (backend mention queue + the Socket Mode JSONL queue)."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.models import ReviewAssignment
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.types import RawAPIDict

_OWNER = "U_OWNER"


def _queued_dm(**fields: str) -> dict[str, RawAPIDict]:
    return {"event": {"type": "message", "channel_type": "im", "user": _OWNER, **fields}}


def _scan_draining(scanner: SlackMentionsScanner, queued: list[dict[str, RawAPIDict]]) -> list[ScanSignal]:
    with TemporaryDirectory() as directory:
        queue = Path(directory) / "slack-events.jsonl"
        queue.write_text("".join(json.dumps(record) + "\n" for record in queued), encoding="utf-8")
        with patch("teatree.backends.slack.receiver.default_queue_path", return_value=queue):
            return scanner.scan()


class TestSlackMentionsScanner(TestCase):
    def _make_backend(self, *, mentions: list | None = None) -> MagicMock:
        backend = MagicMock()
        backend.user_id = _OWNER
        backend.fetch_mentions.return_value = mentions or []
        backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}
        return backend

    def test_surfaces_api_mentions(self) -> None:
        backend = self._make_backend(mentions=[{"ts": "1.0", "user": _OWNER, "text": "hey @bot"}])
        scanner = SlackMentionsScanner(backend=backend)

        signals = scanner.scan()

        assert len(signals) == 1
        assert signals[0].kind == "slack.mention"
        assert "hey @bot" in signals[0].summary

    def test_merges_socket_mode_queue_events(self) -> None:
        backend = self._make_backend()
        scanner = SlackMentionsScanner(backend=backend)
        queued_events = [
            {"event": {"type": "app_mention", "ts": "3.0", "user": _OWNER, "text": "queued mention"}},
            _queued_dm(ts="4.0", text="queued dm"),
        ]

        signals = _scan_draining(scanner, queued_events)

        assert len(signals) == 2
        kinds = {s.kind for s in signals}
        assert kinds == {"slack.mention", "slack.dm"}

    def test_ignores_non_im_queued_messages(self) -> None:
        backend = self._make_backend()
        scanner = SlackMentionsScanner(backend=backend)
        queued = [{"event": {"type": "message", "channel_type": "channel", "ts": "5.0", "text": "not im"}}]

        signals = _scan_draining(scanner, queued)

        assert len(signals) == 0

    def test_fetches_mentions_with_no_since_cursor(self) -> None:
        backend = self._make_backend()
        scanner = SlackMentionsScanner(backend=backend)

        _scan_draining(scanner, [])

        backend.fetch_mentions.assert_called_once_with()

    def test_dm_signal_carries_permalink(self) -> None:
        """Each ``slack.dm`` signal carries the message permalink.

        Renderer-side the line is `[ov] DMs (N): <permalink1> · …` —
        resolving the permalink lazily at render time would hit Slack
        once per tick per DM. The scanner enriches once at scan time
        and caches the URL in the signal payload.
        """
        backend = self._make_backend()
        backend.get_permalink.return_value = "https://slk.example/archives/D123/p2000000"
        scanner = SlackMentionsScanner(backend=backend)

        signals = _scan_draining(scanner, [_queued_dm(ts="2.0", text="dm text", channel="D123")])

        assert len(signals) == 1
        assert signals[0].kind == "slack.dm"
        assert signals[0].payload.get("permalink") == "https://slk.example/archives/D123/p2000000"
        backend.get_permalink.assert_called_once_with(channel="D123", ts="2.0")

    def test_dm_signal_permalink_empty_on_lookup_failure(self) -> None:
        """When ``get_permalink`` raises or returns empty, the signal still emits.

        Renderer falls back to the bare ``ts`` as label — Slack outages
        must not break statusline rendering.
        """
        backend = self._make_backend()
        backend.get_permalink.side_effect = RuntimeError("api down")
        scanner = SlackMentionsScanner(backend=backend)

        signals = _scan_draining(scanner, [_queued_dm(ts="2.0", text="dm text", channel="D123")])

        assert len(signals) == 1
        assert signals[0].payload.get("permalink") == ""

    def test_dm_signal_permalink_skipped_when_channel_missing(self) -> None:
        """Signals without ``event.channel`` get an empty permalink.

        When ``channel`` is missing the backend is not called — there's
        nothing to resolve.
        """
        backend = self._make_backend()
        scanner = SlackMentionsScanner(backend=backend)

        signals = _scan_draining(scanner, [_queued_dm(ts="2.0", text="dm text")])

        assert signals[0].payload.get("permalink") == ""
        backend.get_permalink.assert_not_called()


class TestAColleaguesMentionIsAnsweredNeverReviewed(TestCase):
    def test_only_the_admins_mention_with_a_merge_request_link_becomes_a_review_and_a_mention_signal(self) -> None:
        link = "https://gitlab.com/acme/widgets/-/merge_requests/7"
        mentions = [
            {"type": "app_mention", "ts": "1.0", "channel": "C1", "user": _OWNER, "text": f"<@U_BOT> review {link}"},
            {"type": "app_mention", "ts": "2.0", "channel": "C1", "user": "U_COLLEAGUE", "text": f"<@U_BOT> {link}?"},
        ]
        backend = MagicMock(user_id=_OWNER)
        backend.fetch_mentions.return_value = mentions
        backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}

        # The answer cycle takes a colleague's mention once it is admitted; the scanner must not review it.
        with (
            patch("teatree.loop.scanners.slack_mentions.reaches_the_answer_cycle", return_value=True),
            patch(
                "teatree.loop.owner_identity.registered_colleague_slack_ids", return_value=frozenset({"U_COLLEAGUE"})
            ),
        ):
            signals = _scan_draining(SlackMentionsScanner(backend=backend), [])

        assert [(signal.kind, signal.payload["ts"]) for signal in signals] == [("slack.mention", "1.0")]
        assert list(ReviewAssignment.objects.values_list("slack_ts", flat=True)) == ["1.0"]
