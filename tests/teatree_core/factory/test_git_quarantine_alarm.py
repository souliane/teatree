from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.factory.git_quarantine_alarm import raise_quarantine_alarm
from teatree.core.models import BotPing
from teatree.core.owner_dm import admin_post_contract
from teatree.types import RawAPIDict


class TestAQuarantineReachesTheOwner(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp(self, tmp_path: Path) -> None:
        self.record = tmp_path / "checkout.json"
        self.record.write_text("{}", encoding="utf-8")

    def setUp(self) -> None:
        self.backend = MagicMock()
        self.backend.open_dm.return_value = "D-OWNER"
        self.backend.post_message.side_effect = self._checked_post
        admin_post_contract.reset_recent_posts()
        self.enterContext(patch.object(admin_post_contract, "admin_bound", return_value=True))
        self.backend.get_permalink.return_value = "https://acme.slack.com/archives/D-OWNER/p1800000000000001"
        self.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U-OWNER"))
        self.enterContext(patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(self.backend, None)))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))

    @staticmethod
    def _checked_post(*, channel: str, text: str, thread_ts: str = "", blocks: object = None) -> RawAPIDict:
        """The check the real transport runs on every admin-bound message, then Slack's answer."""
        message = admin_post_contract.AdminMessage(
            channel=channel, text=text, thread_ts=thread_ts, blocks=cast("list[RawAPIDict] | None", blocks)
        )
        admin_post_contract.check(message)
        return {"ok": True, "ts": "1800000000.000001"}

    def test_the_notice_is_posted_and_not_only_recorded(self) -> None:
        raise_quarantine_alarm(self.record, 2)

        self.backend.post_message.assert_called_once()
        assert "git configuration gained 2 key(s)" in self.backend.post_message.call_args.kwargs["text"]
        assert not BotPing.objects.filter(status=BotPing.Status.PULLED).exists()
