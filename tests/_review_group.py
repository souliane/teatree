from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.core.overlay_loader import get_all_overlays
from tests._declared_repos import declaring
from tests._followup_forge_kit import declare_setting

REVIEW_GROUP_HANDLE = "reviewers"
FALLBACK_GROUP_ID = "S0FALLBACK"
REVIEW_CHANNEL_ID = "C0REVIEW"
REVIEW_REQUEST_MENTION = "<@UREVIEWBOT1>"


@contextmanager
def review_group_mention(group_id: str) -> Iterator[None]:
    """Stage the overlay's review group: its subteam mention, or none when *group_id* is empty."""
    mention = f"<!subteam^{group_id}>" if group_id else ""
    overlay = SimpleNamespace(review_group_mention=lambda _messaging, _channel_id: mention)
    with patch("teatree.loop.scanners.review_nag_mention.get_overlay", return_value=overlay):
        yield


@contextmanager
def review_group_settings(*, handle: str = REVIEW_GROUP_HANDLE, fallback: str = FALLBACK_GROUP_ID) -> Iterator[None]:
    """Configure the nag's review group: its channel, the handle it resolves first, the id it falls back to."""
    with (
        declaring(review_channels={"review": REVIEW_CHANNEL_ID}, engineering_review_channel="review"),
        pytest.MonkeyPatch.context() as monkeypatch,
    ):
        declare_setting(monkeypatch, "REVIEW_NAG_GROUP_HANDLE", handle)
        declare_setting(monkeypatch, "REVIEW_NAG_FALLBACK_MENTION", fallback)
        yield


@contextmanager
def review_request_mention(overlay_name: str) -> Iterator[None]:
    overlays = get_all_overlays()
    overlay = overlays.get(overlay_name, overlays["t3-teatree"])
    with (
        patch(
            "teatree.core.review.review_request_text.get_all_overlays", return_value={**overlays, overlay_name: overlay}
        ),
        patch.dict(overlay.config.__dict__, review_request_mention=REVIEW_REQUEST_MENTION),
    ):
        yield
