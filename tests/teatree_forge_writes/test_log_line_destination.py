"""An empty forge write log destination makes no Slack call: no backend is built and nothing is posted."""

import os
from unittest.mock import MagicMock, patch

from teatree.forge_writer.slack_log import LOG_CHANNEL_SETTING
from teatree.forge_writes import log_line
from teatree.forge_writes.limits import WriteLimits
from teatree.seam_default.config import DefaultOverlayConfig

LIMITS = WriteLimits(per_item_per_hour=1, per_day=1, label_allowlist=())


def test_an_empty_log_destination_builds_no_backend_and_posts_nothing() -> None:
    with patch.dict(os.environ, {LOG_CHANNEL_SETTING: ""}), patch.object(log_line, "messaging_from_overlay") as build:
        posted = log_line.post_text("a line", LIMITS)
        log_line.announce(MagicMock(), LIMITS)

    assert (posted, build.called) == (False, False)


def test_the_overlay_carries_no_log_channel_of_its_own() -> None:
    """The writer's environment is the one home of the channel; a second one in the overlay would drift from it."""
    assert not {name for name in DefaultOverlayConfig.model_fields if "log_channel" in name}
