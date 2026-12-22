"""A null registry owner must never become a Slack recipient."""

from typing import cast
from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.cli.slack.dm_provisioning import ProvisionResult, provision_overlay_dm_channel
from teatree.core.models import ConfigSetting
from teatree.utils.secrets import write_pass


class TestNullOwnerDmProvisioning(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value(
            "overlays",
            {
                "acme": {
                    "messaging_backend": "slack",
                    "slack_token_ref": "acme/slack",
                    "slack_user_id": None,
                }
            },
        )
        assert write_pass("acme/slack-bot", "xoxb-" + "placeholder")

    def test_a_null_registry_owner_falls_back_to_the_canonical_owner(self) -> None:
        assert write_pass("slack/user-id", "U_OWNER")
        response = httpx.Response(
            200,
            json={"ok": True, "channel": {"id": "D_OWNER"}},
            request=httpx.Request("POST", "https://slack.com/api/conversations.open"),
        )

        with patch("teatree.backends.slack.http.httpx.post", return_value=response) as post:
            result = provision_overlay_dm_channel(overlay_name="acme")

        assert result.status is ProvisionResult.PROVISIONED
        assert result.channel_id == "D_OWNER"
        assert post.call_count == 1
        assert post.call_args.kwargs["json"] == {"users": "U_OWNER"}
        registry = cast("dict[str, dict[str, str]]", ConfigSetting.objects.get_effective("overlays"))
        assert registry["acme"]["slack_dm_channel_id"] == "D_OWNER"

    def test_a_null_registry_owner_without_a_canonical_owner_skips_the_network(self) -> None:
        response = httpx.Response(
            200,
            json={"ok": True, "channel": {"id": "D_WRONG"}},
            request=httpx.Request("POST", "https://slack.com/api/conversations.open"),
        )
        with patch("teatree.backends.slack.http.httpx.post", return_value=response) as post:
            result = provision_overlay_dm_channel(overlay_name="acme")

        assert result.status is ProvisionResult.SKIPPED_NO_USER_ID
        post.assert_not_called()
        registry = cast("dict[str, dict[str, str]]", ConfigSetting.objects.get_effective("overlays"))
        assert "slack_dm_channel_id" not in registry["acme"]
